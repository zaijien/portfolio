"""Register, audit and independently verify one archived candidate family."""

import argparse
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
from typing import Literal

from pydantic import Field

from agents.strategy_research import save_report
from store.timeutil import iso_ts, now, parse_ts
from strategies.action_ledger import fingerprint
from strategies.all_a_evidence import Day, Record
from strategies.momentum_validation import first_difference
from strategies.portfolio_report import build_portfolio_report
from strategies.research_data import restore_inputs
from strategies.trial_ledger import TrialLedger
from strategies.trial_statistics import Label, TrialPlan, audit_returns, split_labels
from strategies.weekly_research import StrategyRules, run_weekly
from web.strategy_archive import verify_archive


class Stress(Record):
    kind: Literal["halt", "opening_gap"]
    day: Day
    code: str = Field(pattern=r"^[0-9]{6}$")
    gap: float = Field(default=0, gt=-1, le=5)


class ArchivePlan(TrialPlan):
    purpose: Literal["engineering", "prospective"]
    data_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    approved_rules: dict
    experiment_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    labels_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    stress: list[Stress] = Field(default_factory=list, max_length=20)


class Finding(Record):
    failure_condition: str = Field(min_length=1, max_length=1200)
    evidence: str = Field(min_length=1, max_length=3000)
    reproduction: str = Field(min_length=1, max_length=2000)


class ReviewNotes(Record):
    findings: list[Finding] = Field(min_length=1, max_length=20)


def _source_version() -> str:
    paths = [Path(__file__), Path(__file__).resolve().parents[1] / "strategies/trial_statistics.py"]
    return fingerprint({path.name: sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest() for path in paths})


def register(plan: ArchivePlan) -> dict:
    registration = {"version": 1, "registered_at": iso_ts(now()), "source": _source_version(),
                    "plan": plan.model_dump(mode="json")}
    return {**registration, "sha256": fingerprint(registration)}


def _stress(plan: ArchivePlan, report: dict, inputs: dict) -> list:
    if not plan.stress:
        return []
    if report.get("comparison") != "market_only" or report.get("engine") != "localquant-weekly-v1":
        return [{"status": "unsupported_engine", **scenario.model_dump()} for scenario in plan.stress]
    source = restore_inputs(inputs["data"])
    results = []
    for scenario in plan.stress:
        row = scenario.model_dump()
        day, code = scenario.day, scenario.code
        if (not report["start"] <= day <= report["end"] or day not in source.stocks.get(code, {})
                or day > plan.folds[-1].validation.end):
            results.append({**row, "status": "source_bar_unavailable"})
            continue
        original = source.stocks[code][day]
        bars = source.stocks[code].copy()
        if scenario.kind == "halt":
            del bars[day]
        else:
            bars[day] = replace(original, open=original.open * (1 + scenario.gap))
        outcome = run_weekly(replace(source, stocks={**source.stocks, code: bars}), report["start"],
                             StrategyRules.model_validate(report["plan"]["rules"]), "market", report["initial_cash"],
                             positive_only=report["execution_parameters"]["positive_score_required"])
        results.append({**row, "status": "replayed", "metrics": outcome["metrics"],
                        "orders_on_day": [order for order in outcome["orders"] if order["date"] == day],
                        "return_delta": outcome["metrics"]["net_return"] - report["arms"]["market"]["metrics"]["net_return"]})
    return results


def audit(folder: Path, registration: dict, label_path: Path | None = None, ledger_path: Path | None = None,
          ledger_through: int | None = None) -> dict:
    if (registration["source"] != _source_version()
            or registration["sha256"] != fingerprint({key: value for key, value in registration.items() if key != "sha256"})):
        raise ValueError("登记指纹或裁决源码版本不符")
    plan = ArchivePlan.model_validate(registration["plan"])
    state = json.loads((folder / "state.json").read_bytes())
    request = state["request"]
    if (state["status"] != "completed" or request.get("comparison", "standard") != plan.comparison
            or state.get("experiment_id", state["id"]) != plan.experiment_id
            or state.get("approved_rules") != plan.approved_rules or state.get("inputs_file_sha256") != plan.data_sha256):
        raise ValueError("任务和预登记的实验、数据或规则不符")
    if request["end"] > plan.folds[-1].validation.end:
        raise ValueError("审计归档包含最后一个滚动验证日之后的日期")
    if plan.purpose == "prospective" and parse_ts(state["approved_at"]) <= parse_ts(registration["registered_at"]):
        raise ValueError("预登记须早于候选审批")
    if verify_archive(folder, state)["status"] != "verified":
        raise ValueError("试验归档未通过完整性检查")
    report = json.loads((folder / "report.json").read_bytes())
    inputs = json.loads((folder / "inputs.json").read_bytes())
    frozen = inputs.get("data", {})
    if any(day > plan.folds[-1].validation.end for day in frozen.get("days", [])):
        raise ValueError("滚动归档的行情输入含验证截止日之后的会话")
    portfolio = build_portfolio_report(report, inputs)
    if "portfolio_report" in report and portfolio != report["portfolio_report"]:
        raise ValueError("归档组合报告与复算不同")
    history = None
    if ledger_path:
        history = TrialLedger(ledger_path).history(plan.experiment_id, through=ledger_through)
    if plan.purpose == "prospective" and (
        not history or any(
            row["run_id"] != state["id"] and (row["status"] != "completed"
                or row["strategy_id"] != state.get("strategy_id") or row["data_sha256"] != state.get("inputs_file_sha256"))
            for row in history["runs"])
        or not any(row["run_id"] == state["id"] and row["status"] == "completed" for row in history["runs"])
    ):
        plan = plan.model_copy(update={"selection_history_complete": False})
    arms = portfolio["arms"]
    series = {}
    for name, arm in arms.items():
        relative = arm.get("relative", {})
        series[name] = (relative.get("daily_excess", {}) if relative.get("benchmark") == plan.benchmark
                        and arm["status"] == "available" else {})
    calendar = frozen.get("days", [])
    if not calendar and "all_a_tape" in inputs:
        calendar = inputs["all_a_tape"]["evidence"]["calendars"]["SSE"]["sessions"]
    labels = None
    if plan.labels_sha256:
        if label_path is None:
            raise ValueError("本计划需要冻结的收益标签时点文件")
        label_bytes = label_path.read_bytes()
        if sha256(label_bytes).hexdigest() != plan.labels_sha256:
            raise ValueError("收益标签文件与预登记不一致")
        labels = {"sha256": plan.labels_sha256, "status": "partition_review_only",
                  "windows": split_labels(plan, calendar, [Label.model_validate(row) for row in json.loads(label_bytes)])}
        plan = plan.model_copy(update={"selection_history_complete": False})
    result = {
        "version": 1, "purpose": plan.purpose, "registration_sha256": registration["sha256"],
        "archive_job_id": state["id"], "archive_report_sha256": sha256((folder / "report.json").read_bytes()).hexdigest(),
        "statistics": audit_returns(plan, series, calendar), "labels": labels,
        "ledger_summary": {key: value for key, value in history.items() if key not in ("events", "runs")} if history else None,
        "execution_cost_scenarios": {name: arm["trades"]["market_impact"] for name, arm in arms.items() if "trades" in arm},
        "market_scenarios": _stress(plan, report, inputs),
    }
    return {**result, "sha256": fingerprint(result)}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("schema")
    register_cmd = sub.add_parser("register")
    register_cmd.add_argument("--plan", type=Path, required=True)
    register_cmd.add_argument("--registration", type=Path, required=True)
    for name in ("audit", "verify", "review"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--archive", type=Path, required=True)
        cmd.add_argument("--registration", type=Path, required=True)
        cmd.add_argument("--report", type=Path, required=True)
        cmd.add_argument("--labels", type=Path)
        cmd.add_argument("--ledger", type=Path)
        if name == "review":
            cmd.add_argument("--notes", type=Path, required=True)
            cmd.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "schema":
            print(json.dumps(ArchivePlan.model_json_schema(), ensure_ascii=False, indent=2))
        elif args.command == "register":
            plan = ArchivePlan.model_validate_json(args.plan.read_bytes())
            save_report(args.registration, register(plan))
        else:
            saved = None if args.command == "audit" else json.loads(args.report.read_bytes())
            through = (saved.get("ledger_summary") or {}).get("through") if saved is not None else None
            result = audit(args.archive, json.loads(args.registration.read_bytes()), args.labels, args.ledger, through)
            if args.command == "audit":
                save_report(args.report, result)
                print(result["statistics"]["status"])
            else:
                difference = first_difference(saved, result)
                if args.command == "review":
                    if difference:
                        raise ValueError("裁决回执须独立复算一致，才能登记失效证据")
                    review = {"audit_sha256": result["sha256"], "at": iso_ts(now()),
                              "notes": ReviewNotes.model_validate_json(args.notes.read_bytes()).model_dump(mode="json")}
                    save_report(args.output, {**review, "sha256": fingerprint(review)})
                    return 0
                print(json.dumps({"status": "different", "first_difference": difference} if difference else
                                 {"status": "matched"}, ensure_ascii=False))
                return 1 if difference else 0
        return 0
    except (OSError, TypeError, ValueError, KeyError, RuntimeError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
