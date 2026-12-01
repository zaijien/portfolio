"""Pre-registration and staged adjudication for the fixed all-A benchmark."""

from hashlib import sha256
from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator

from strategies.action_ledger import fingerprint
from strategies.all_a_benchmark import run_evidence, verify_tape
from strategies.all_a_evidence import LOOKBACK, REBALANCE, BenchmarkRequest, EvidenceSet, Record
from strategies.momentum_validation import Fold, Window


class AllAStudyPlan(Record):
    purpose: Literal["engineering", "formal"]
    hypothesis: str = Field(min_length=1, max_length=2000)
    failure_condition: str = Field(min_length=1, max_length=2000)
    development: Window
    rolling: list[Fold] = Field(min_length=2, max_length=12)
    holdout: Window
    holdout_tape_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    min_excess: float
    max_drawdown: float = Field(ge=0, le=1)
    min_decision_coverage: float = Field(gt=0, le=1)
    min_order_fill_rate: float = Field(gt=0, le=1)
    min_initial_entry_coverage: float = Field(gt=0, le=1)

    @model_validator(mode="after")
    def separate_phases(self):
        last_end = self.development.end
        for fold in self.rolling:
            if fold.train.start < self.development.start or fold.validation.start <= last_end:
                raise ValueError("开发期和各滚动验证段须依次前移且互不重叠")
            last_end = fold.validation.end
        first = self.rolling[0]
        if first.train.end > self.development.end or self.holdout.start <= last_end:
            raise ValueError("首轮训练须在开发期内，最终留出须在滚动验证之后")
        return self


RULES = {
    "lookback": LOOKBACK, "top_fraction": 0.20, "rebalance_sessions": REBALANCE,
    "rank_ties": "security_id_ascending", "rounding": "ceil_eligible_fraction",
    "weighting": "equal", "direction": "long_only", "benchmark": "same_eligible_pool_equal_weight",
    "rebalance_anchor": "first_session_per_window", "signal": "close", "execution": "next_open",
    "unfilled": "no_substitute_or_retry_between_rebalances",
    "initial_positions": "cash_only_per_window", "dividend_tax_policy": "gross",
}


def register_study(tape: dict, plan: AllAStudyPlan) -> dict:
    request, data = verify_tape(tape)
    return _study_registration(tape, plan, request, data)


def _study_registration(tape: dict, plan: AllAStudyPlan, request: BenchmarkRequest, data: EvidenceSet) -> dict:
    if not (request.start == plan.development.start and request.end == plan.rolling[-1].validation.end
            and request.end < plan.holdout.start):
        raise ValueError("滚动冻结包须从开发期起始日至最后一个滚动验证日结束")
    if plan.purpose == "formal" and data.scope != "full_market":
        raise ValueError("正式验证需要全市场范围的冻结资料")
    if any(day > request.end for collection in (data.quotes, data.openings, data.statuses, data.rosters, data.quote_requests)
           for history in collection.values() for day in history):
        raise ValueError("滚动冻结包含最后一个滚动验证日之后的逐日观察资料")
    receipt = {
        "schema_version": 1, "engine": tape["engine"], "tape_sha256": tape["sha256"],
        "evidence_scope": data.scope, "request": request.model_dump(mode="json"),
        "adjudication_sha256": sha256(Path(__file__).read_bytes().replace(b"\r\n", b"\n")).hexdigest(),
        "rules": RULES.copy(), "plan": plan.model_dump(mode="json"),
    }
    return {**receipt, "sha256": fingerprint(receipt)}


def _execution_coverage(arm: dict, expected_decisions: int) -> dict:
    decisions = arm["decisions"]
    orders = arm["orders"]
    fills = [row for row in orders if row["status"] == "simulated_fill"]
    first = decisions[0] if decisions else None
    selected = set(first["selected"]) if first else set()
    entered = {row["code"] for row in fills if first and row["date"] == first["execution_date"]
               and row["side"] == "buy" and row["code"] in selected}
    return {
        "decision_coverage": sum(bool(row["selected"]) for row in decisions) / expected_decisions
        if expected_decisions else 0,
        "order_fill_rate": len(fills) / len(orders) if orders else 0,
        "initial_entry_coverage": len(entered) / len(selected) if selected else 0,
        "scheduled_decisions": expected_decisions, "orders": len(orders), "fills": len(fills),
        "initial_selected": len(selected), "initial_entered": len(entered),
    }


def _judge_window(tape: dict, request: BenchmarkRequest, data: EvidenceSet, window: Window, plan: AllAStudyPlan) -> dict:
    scoped = request.model_copy(update=window.model_dump())
    outcome = run_evidence(data, scoped, fingerprint({"parent": tape["sha256"], "request": scoped.model_dump(mode="json")}))
    arms = ("momentum", "benchmark")
    window_result = {"window": window.model_dump(), "outcome": outcome, "coverage": {}, "checks": {}}
    qualification = {reason for arm in arms for reason in outcome.get(arm, {}).get("qualification_issues", [])}
    if outcome["status"] == "data_blocked" or qualification - {"no_simulated_fills"}:
        return {**window_result, "verdict": "data_blocked"}
    sessions = sum(window.start <= day <= window.end for day in data.calendars["SSE"].sessions)
    expected = (max(0, sessions - 1) + REBALANCE - 1) // REBALANCE
    minimums = {"decision_coverage": plan.min_decision_coverage, "order_fill_rate": plan.min_order_fill_rate,
                "initial_entry_coverage": plan.min_initial_entry_coverage}
    for arm in arms:
        coverage = _execution_coverage(outcome[arm], expected)
        window_result["coverage"][arm] = coverage
        window_result["checks"][arm] = {name: coverage[name] >= value for name, value in minimums.items()}
    metrics = outcome["momentum"].get("metrics", {})
    window_result["checks"]["performance"] = {
        "min_excess": metrics.get("excess_vs_eligible_equal_weight", -float("inf")) >= plan.min_excess,
        "max_drawdown": metrics.get("max_drawdown", float("inf")) <= plan.max_drawdown,
    }
    passed = all(all(checks.values()) for checks in window_result["checks"].values())
    return {**window_result, "verdict": "passed" if passed else "failed"}


def run_rolling(tape: dict, receipt: dict) -> dict:
    request, data = verify_tape(tape)
    plan = AllAStudyPlan.model_validate(receipt["plan"])
    if _study_registration(tape, plan, request, data) != receipt:
        raise ValueError("预登记计划、输入或裁决程序与登记指纹不一致")
    windows = []
    for fold in plan.rolling:
        training = _judge_window(tape, request, data, fold.train, plan)
        validation = _judge_window(tape, request, data, fold.validation, plan)
        verdict = "data_blocked" if training["verdict"] == "data_blocked" else validation["verdict"]
        windows.append({"train": training, "validation": validation, "verdict": verdict})
    verdicts = {window["verdict"] for window in windows}
    status = "data_blocked" if "data_blocked" in verdicts else "failed" if "failed" in verdicts else "passed"
    result = {"phase": "rolling", "status": status, "registration_sha256": receipt["sha256"], "windows": windows}
    return {**result, "sha256": fingerprint(result)}


def run_holdout(rolling_tape: dict, receipt: dict, rolling_report: dict, load_holdout) -> dict:
    actual = run_rolling(rolling_tape, receipt)
    if actual != rolling_report or actual["status"] != "passed":
        raise ValueError("滚动结果须复算一致并通过，才能读取最终留出资料")
    plan = AllAStudyPlan.model_validate(receipt["plan"])
    tape = load_holdout()
    if tape.get("sha256") != plan.holdout_tape_sha256:
        raise ValueError("最终留出资料指纹与预登记不一致")
    request, data = verify_tape(tape)
    scope = {**receipt["request"], **plan.holdout.model_dump()}
    if request.model_dump(mode="json") != scope or data.scope != receipt["evidence_scope"]:
        raise ValueError("最终留出的日期、执行参数或覆盖范围与预登记不一致")
    judged = _judge_window(tape, request, data, plan.holdout, plan)
    result = {"phase": "holdout", "status": judged["verdict"], "registration_sha256": receipt["sha256"],
              "rolling_sha256": rolling_report["sha256"], "holdout_tape_sha256": tape["sha256"], "result": judged}
    return {**result, "sha256": fingerprint(result)}
