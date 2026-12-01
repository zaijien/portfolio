"""Run one timed, local collection or forward-account operation."""

import argparse
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
import sqlite3
import sys
from uuid import uuid4

from agents.strategy_research import save_report
from main import db_file, load_settings
from quant.sse_schedule import SSE_NOTICES, scheduled_session
from scripts.collect_sentiment_data import collect
from scripts.sentiment_study import STORE
from store.timeutil import FORWARD_CUTOFF, cutoff_on, iso_ts, now, parse_ts
from strategies.sentiment_calendar import load_sentiment_calendar
from strategies.sentiment_forward import (
    check_forward_plan, continuing_ledger, execution_revision, read_json, record_decision, seal_ready,
    timed_daily,
)
from strategies.sentiment_study import digest


def _finalize(root: Path, stamp) -> dict:
    day = stamp.date().isoformat()
    if stamp < cutoff_on(day, FORWARD_CUTOFF):
        raise ValueError("18:00 截止前保留输入，截止后才能冻结")
    source = load_sentiment_calendar(root)
    if not source.verified:
        raise ValueError("前瞻流程需要已核验的交易日历")
    studies = {}
    database = db_file(load_settings())
    revision = execution_revision()
    for plan_path in sorted((root / "forward").glob("*/plan.json")):
        study = read_json(plan_path)
        directory = plan_path.parent
        end = study["config"].get("end_on")
        if not end:
            studies[study["id"]] = {"status": "needs_end_date"}
            continue
        if (directory / "sealed.json").exists():
            studies[study["id"]] = {"status": "sealed"}
            continue
        aborted_path = directory / "aborted.json"
        if aborted_path.exists():
            studies[study["id"]] = {"status": "aborted", "reason": read_json(aborted_path)["reason"]}
            continue
        try:
            check_forward_plan(study, revision)
        except (KeyError, ValueError) as exc:
            studies[study["id"]] = {"status": "blocked", "reason": str(exc)}
            continue
        through = min(day, end)
        expected = date.fromisoformat(through)
        while not scheduled_session(expected):
            expected -= timedelta(days=1)
        expected_day = expected.isoformat()
        since = parse_ts(study["registered_at"]).date().isoformat()
        previous = [value for value in source.calendar.dates if since <= value < expected_day]
        for value in (*previous, expected_day):
            record_decision(root, study, value, source, database, stamp)
        receipts = [read_json(path) for path in sorted((directory / "decisions").glob("*.json")) if path.stem <= through]
        days = [value for value in source.calendar.dates if since <= value <= through]
        observations = {}
        rejected = {}
        for value in days:
            try:
                observation = timed_daily(root, value)
            except (OSError, ValueError) as exc:
                rejected[value] = str(exc)
                continue
            if observation is not None:
                observations[value] = observation
        try:
            result = continuing_ledger(study, receipts, days, observations)
        except ValueError as exc:
            result = {"status": "provisional", "assessment_ready": False, "arms": {}, "reason": str(exc)}
        if rejected:
            result["rejected_sessions"] = rejected
        if not result.get("missing_session") and (not days or days[-1] != expected_day):
            result.update(status="provisional", missing_session=expected_day, assessment_ready=False)
        result.update(study_id=study["id"], checked_at=iso_ts(stamp))
        name = directory / "ledger" / f"{through}.json"
        if not name.is_file():
            save_report(name, result)
        status = result["status"]
        if day >= end:
            if not seal_ready(result):
                reason = result.get("reason") or "到期时没有完整的共同有效周，或账本尚有待核验行情"
                save_report(aborted_path, {"study_id": study["id"], "end_on": end,
                                           "aborted_at": iso_ts(stamp), "reason": reason,
                                           "ledger": result, "decisions": receipts})
                studies[study["id"]] = {"status": "aborted", "reason": reason}
                continue
            sealed = {"plan": study, "sealed_at": iso_ts(stamp), "end_on": end,
                      "coverage_status": "complete",
                      "ledger": result, "decisions": receipts}
            save_report(directory / "sealed.json", {**sealed, "seal_sha256": digest(sealed)})
            status = "sealed"
        studies[study["id"]] = {"status": status, "through": result.get("through"),
                                 "last_decision": {k: v for k, v in receipts[-1].items() if k != "snapshot"}
                                 if receipts else None}
    return {"studies": studies, "has_daily": (root / "daily" / f"{day}.json").is_file()}


def run(root: Path, action: str) -> dict:
    stamp = now()
    day = stamp.date().isoformat()
    root.mkdir(parents=True, exist_ok=True)
    record = {"action": action, "day": day, "started_at": iso_ts(stamp)}
    try:
        with closing(sqlite3.connect(root / "runner-lock.db", timeout=0)) as lock:
            lock.execute("BEGIN IMMEDIATE")
            if stamp.date().year not in SSE_NOTICES:
                record.update(status="blocked", reason="需要补入下一年度上交所官方交易安排")
            elif not scheduled_session(stamp.date()):
                record.update(status="closed")
            elif action == "collect":
                present = timed_daily(root, day)
                if present is not None:
                    record.update(status="already_collected")
                else:
                    path = collect(root, session=True)
                    record.update(status="collected", daily_file=path.name)
            else:
                record.update(status="finished", **_finalize(root, stamp))
    except sqlite3.OperationalError as exc:
        record.update(status="busy" if "locked" in str(exc).lower() else "failed", reason=str(exc))
    except (ImportError, KeyError, OSError, RuntimeError, ValueError) as exc:
        record.update(status="failed", reason=str(exc))
    record["finished_at"] = iso_ts(now())
    save_report(root / "operations" / f'{stamp.strftime("%Y%m%d-%H%M%S")}-{uuid4().hex[:8]}.json', record)
    return record


def main(argv=None) -> int:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("action", choices=("collect", "finalize", "review"))
    cli.add_argument("--root", type=Path, default=STORE)
    cli.add_argument("--study-id")
    args = cli.parse_args(argv)
    if args.action == "review":
        if not args.study_id:
            cli.error("review 需要 --study-id")
        from main import _load_env
        from models.deepseek import ModelCallError, build_adapter
        from strategies.sentiment_forward_review import review_forward

        try:
            report = review_forward(args.root, args.study_id, lambda: build_adapter(load_settings(), _load_env()))
        except (ModelCallError, OSError, ValueError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(report["report"])
        return 0
    record = run(args.root, args.action)
    print(record, file=sys.stderr if record["status"] == "failed" else sys.stdout)
    return int(record["status"] in ("failed", "blocked"))


if __name__ == "__main__":
    raise SystemExit(main())
