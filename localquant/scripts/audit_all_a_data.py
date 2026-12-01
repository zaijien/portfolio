"""Rebuild reviewed historical stock pools and audit the existing data gates."""

import argparse
from collections import Counter
from hashlib import sha256
from pathlib import Path
import json

import httpx

from agents.strategy_research import save_report
from data_layer.http import AccessBlocked, PoliteClient
from data_layer.sources.bse_statistics import daily_count, parse_daily_count
from strategies.all_a_benchmark import preflight
from strategies.all_a_coverage import market_coverage
from strategies.all_a_evidence import ActionCoverage, BenchmarkRequest, EvidenceSet
from strategies.all_a_history import RosterHistory, SourceFiles, reconstruct
from strategies.all_a_import import with_local_calendars
from strategies.bse_archive import OfficialCount, SnapshotDelivery, inspect_snapshot


def coverage_report(data: EvidenceSet, request: BenchmarkRequest) -> dict:
    """List missing layers independently, even when the engine stops at the first gate."""
    markets = market_coverage(data, request)
    sessions, schedule, _, issues = preflight(data, request)
    return {"scope": data.scope, "start": request.start, "end": request.end, "decision_cutoff": request.decision_cutoff,
            "markets": markets,
            "status": "data_blocked" if issues else "ready", "sessions_with_warmup": len(sessions),
            "scheduled_decisions": len(schedule), "engine_issues": issues,
            "engine_issues_by_type": dict(Counter(row["check"] for row in issues))}


def build_rosters(data: EvidenceSet, request: BenchmarkRequest, histories: list[RosterHistory],
                  source_dir: Path) -> tuple[EvidenceSet, list[dict]]:
    sources = SourceFiles(source_dir)
    rosters = {market: rows.copy() for market, rows in data.rosters.items()}
    reviews = data.coverage_review.copy()
    operations = []
    seen = set()
    for history in histories:
        exchange = history.exchange
        if exchange in seen:
            raise ValueError(f"{exchange} 的名单区间重复")
        seen.add(exchange)
        reviews.pop(exchange, None)
        calendar = data.calendars.get(exchange)
        if not calendar or not calendar.start <= request.start < request.end <= calendar.end:
            operations.append({"market": exchange, "verified_sessions": 0, "issues": [{"check": "calendar_uncovered"}]})
            continue
        sessions = [day for day in calendar.sessions if request.start <= day <= request.end]
        restored, audit = reconstruct(history, sessions, data.securities, sources, request.cutoff_time)
        rosters[exchange] = {day: entry for day, entry in rosters.get(exchange, {}).items()
                             if not request.start <= day <= request.end}
        rosters[exchange].update(restored)
        if restored and len(restored) == len(sessions) and data.scope == "full_market":
            reviews[exchange] = ActionCoverage(start=request.start, end=request.end,
                                               evidence=history.change_coverage.evidence)
        operations.append(audit)
    return data.model_copy(update={"rosters": rosters, "coverage_review": reviews}), operations


def capture_bse_counts(sessions: list[str], root: Path) -> dict:
    raw_dir = root / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    entries, errors = {}, {}
    fetched = 0
    with PoliteClient(timeout=8, max_retries=1) as client:
        for session in sessions:
            checkpoint = root / f"{session}.json"
            try:
                if checkpoint.is_file():
                    entry = json.loads(checkpoint.read_bytes())
                    digest = entry["source_sha256"]
                    if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
                        raise ValueError("日报缓存在无效路径")
                    raw = (raw_dir / digest).read_bytes()
                    if (entry["date"] != session or sha256(raw).hexdigest() != digest
                            or entry["count"] != parse_daily_count(raw, session.replace("-", ""))):
                        raise ValueError("日报缓存日期、数量或原始指纹不符")
                else:
                    entry, raw = daily_count(client, session)
                    raw_path = raw_dir / entry["source_sha256"]
                    try:
                        with raw_path.open("xb") as output:
                            output.write(raw)
                    except FileExistsError:
                        if raw_path.read_bytes() != raw:
                            raise ValueError("原始日报文件指纹冲突")
                    save_report(checkpoint, entry)
                    fetched += 1
                entries[session] = entry
            except AccessBlocked as error:
                errors[session] = str(error)
                break
            except (httpx.HTTPError, OSError, RuntimeError, ValueError, KeyError) as error:
                errors[session] = str(error)
    return {"kind": "independent_counts_not_membership", "requested_sessions": len(sessions),
            "verified_count_sessions": len(entries), "fetched": fetched, "reused": len(entries) - fetched,
            "missing_sessions": [day for day in sessions if day not in entries], "errors": errors,
            "entries": entries}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    inspect = sub.add_parser("inspect")
    rebuild = sub.add_parser("rebuild")
    for cmd in (inspect, rebuild):
        cmd.add_argument("--request", required=True, type=Path)
        cmd.add_argument("--evidence", required=True, type=Path)
        cmd.add_argument("--receipt", required=True, type=Path)
    rebuild.add_argument("--history", required=True, type=Path, help="各市场基准名单、已核验的事件与对照资料")
    rebuild.add_argument("--raw-dir", required=True, type=Path, help="按 SHA-256 文件名保留的原始证据")
    rebuild.add_argument("--output", required=True, type=Path)
    counts = sub.add_parser("capture-bse-counts")
    counts.add_argument("--request", required=True, type=Path)
    counts.add_argument("--directory", required=True, type=Path)
    counts.add_argument("--receipt", required=True, type=Path)
    snapshot = sub.add_parser("check-bse-snapshot", help="对照已留存的北交所证券文件、交付时间及日报原件")
    snapshot.add_argument("--request", required=True, type=Path)
    snapshot.add_argument("--evidence", required=True, type=Path, help="包含已核验证券主档的资料包")
    snapshot.add_argument("--xml", required=True, type=Path)
    snapshot.add_argument("--delivery", required=True, type=Path)
    snapshot.add_argument("--count", required=True, type=Path)
    snapshot.add_argument("--count-raw", required=True, type=Path)
    snapshot.add_argument("--receipt", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        paths = [args.receipt, *([args.output] if args.command == "rebuild" else [])]
        if any(path.exists() for path in paths) or len({path.resolve() for path in paths}) != len(paths):
            raise ValueError("请为本次核验使用不同的新输出文件")
        request = BenchmarkRequest.model_validate_json(args.request.read_bytes())
        if args.command == "capture-bse-counts":
            empty = EvidenceSet(scope="sample", securities={}, rosters={}, statuses={}, quotes={},
                                openings={}, action_coverage={}, actions=[])
            calendar = with_local_calendars(empty, request).calendars.get("BSE")
            if not calendar or not calendar.start <= request.start < request.end <= calendar.end:
                raise ValueError("北交所日报采集需要覆盖整个采集窗口的本地核验日历")
            sessions = [day for day in calendar.sessions if request.start <= day <= request.end]
            result = capture_bse_counts(sessions, args.directory)
            save_report(args.receipt, result)
            print(f"{result['verified_count_sessions']}/{len(sessions)}", args.receipt)
            return 2 if result["missing_sessions"] else 0
        data = with_local_calendars(EvidenceSet.model_validate_json(args.evidence.read_bytes()), request)
        if args.command == "check-bse-snapshot":
            delivery = SnapshotDelivery.model_validate_json(args.delivery.read_bytes())
            raw_check = json.loads(args.count.read_bytes())
            count = OfficialCount.model_validate({key: raw_check[key] for key in OfficialCount.model_fields})
            result = inspect_snapshot(args.xml, delivery, count, args.count_raw.read_bytes(), request, data.securities)
            save_report(args.receipt, result)
            print(result["status"], args.receipt)
            return 0 if result["status"] == "anchor_ready" else 2
        operations = []
        if args.command == "rebuild":
            histories = [RosterHistory.model_validate(row) for row in json.loads(args.history.read_bytes())]
            data, operations = build_rosters(data, request, histories, args.raw_dir)
            save_report(args.output, data.model_dump(mode="json"))
        report = {**coverage_report(data, request), "roster_reconstruction": operations}
        if args.command == "rebuild":
            report["compiled_evidence_sha256"] = sha256(args.output.read_bytes()).hexdigest()
        save_report(args.receipt, report)
        print(report["status"], args.receipt)
        return 0 if report["status"] == "ready" else 2
    except (TypeError, OSError, ValueError, KeyError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    raise SystemExit(main())
