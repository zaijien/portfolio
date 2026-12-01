"""Pre-registered, one-factor engineering comparisons on the existing momentum engine."""

from hashlib import sha256
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from store.timeutil import iso_ts, now
from strategies.action_ledger import fingerprint
from strategies.momentum_experiment import MomentumScope, compare_momentum
from strategies.trial_statistics import TrialPlan, audit_returns


class Candidate(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,39}$")
    lookback: Literal[20, 60, 120]
    top_n: int = Field(ge=1, le=5)
    use_market_gate: bool = False

    def parameters(self) -> dict:
        return self.model_dump(exclude={"id"})


class ParameterPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    purpose: Literal["engineering"] = "engineering"
    tape_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    hypothesis: str = Field(min_length=1, max_length=1500)
    scope: MomentumScope
    reference: Candidate
    variants: list[Candidate] = Field(min_length=1, max_length=8)
    statistics: TrialPlan | None = None

    @model_validator(mode="after")
    def one_change_per_variant(self):
        fixed = self.reference.parameters()
        if self.reference.top_n != self.scope.top_n or self.reference.use_market_gate != self.scope.use_market_gate:
            raise ValueError("参考候选的持仓数与市场过滤必须匹配研究范围")
        if self.reference.top_n > len(self.scope.stocks):
            raise ValueError("参考持仓数超出股票池")
        seen = {fingerprint(fixed)}
        ids = {self.reference.id}
        for candidate in self.variants:
            if candidate.top_n > len(self.scope.stocks):
                raise ValueError("目标持仓数超出股票池")
            params = candidate.parameters()
            if candidate.id in ids or fingerprint(params) in seen:
                raise ValueError("候选编号或参数重复")
            if sum(fixed[key] != params[key] for key in fixed) != 1:
                raise ValueError("每个变体相对于参考候选须只改一个参数")
            ids.add(candidate.id)
            seen.add(fingerprint(params))
        if self.statistics is not None:
            stats = self.statistics
            if (stats.holdout is not None or stats.selection_history_complete
                    or stats.comparison != "momentum_parameter_study"
                    or stats.benchmark != "same_pool_equal_weight"
                    or stats.candidates != [self.reference.id, *(item.id for item in self.variants)]):
                raise ValueError("工程统计须使用全部登记候选和固定同池基准，保留正式留出隔离")
            if any(fold.train.start < self.scope.start or fold.validation.end > self.scope.end
                   for fold in stats.folds):
                raise ValueError("统计窗口须落在已冻结的研究区间内")
        return self


def _source() -> str:
    own = Path(__file__)
    paths = (own, own.with_name("trial_statistics.py"))
    return fingerprint({path.name: sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest() for path in paths})


def register(plan: ParameterPlan) -> dict:
    body = {"version": 1, "source_sha256": _source(), "registered_at": iso_ts(now()),
            "plan": plan.model_dump(mode="json")}
    return {**body, "sha256": fingerprint(body)}


def _check_input_end(tape: dict, end: str) -> None:
    data = tape["data"]
    if data["announcements"] or data["sentiment"]:
        raise ValueError("纯行情参数实验要求冻结包内无公告和情绪信号")
    days = data["days"]
    quotes = [data["index"], *data["stocks"].values()]
    if any(session > end for session in days) or any(date > end for bars in quotes for date in bars):
        raise ValueError("冻结行情包含研究截止日之后的交易日或报价")


def _audit(plan: TrialPlan, outcomes: list[dict], calendar: list[str] | None) -> dict:
    unqualified = {row["candidate"]["id"]: row["status"] for row in outcomes if row["status"] != "complete"}
    if unqualified or not calendar:
        return {"status": "unqualified_candidate", "candidates": unqualified}
    unavailable = [row["candidate"]["id"] for row in outcomes
                   if row["result"]["metrics"]["excess_vs_pool"] is None]
    if unavailable:
        return {"status": "same_pool_benchmark_unqualified", "candidates": unavailable}
    panel = {}
    reference = outcomes[0]["same_pool_benchmark"]["risk_by_valuation"]["excluding_unsettled"]["daily_returns"]
    for row in outcomes:
        benchmark = row["same_pool_benchmark"]["risk_by_valuation"]["excluding_unsettled"]["daily_returns"]
        series = row["result"]["metrics"]["risk_by_valuation"]["excluding_unsettled"]["daily_returns"]
        if benchmark != reference or [item["date"] for item in series] != calendar or [
            item["date"] for item in benchmark
        ] != calendar:
            return {"status": "unaligned_benchmark_or_returns", "candidate": row["candidate"]["id"]}
        panel[row["candidate"]["id"]] = {
            item["date"]: item["return"] - peer["return"] if item["return"] is not None and peer["return"] is not None else None
            for item, peer in zip(series, benchmark, strict=True)
        }
    return audit_returns(plan, panel, calendar)


def run(tape: dict, registration: dict) -> dict:
    body = {k: v for k, v in registration.items() if k != "sha256"}
    if (registration["source_sha256"] != _source() or registration["version"] != 1
            or registration["sha256"] != fingerprint(body)):
        raise ValueError("参数登记指纹或源码版本不符")
    plan = ParameterPlan.model_validate(registration["plan"])
    if (tape["sha256"] != plan.tape_sha256
            or tape["sha256"] != fingerprint({key: value for key, value in tape.items() if key != "sha256"})):
        raise ValueError("冻结资料与登记不符")
    _check_input_end(tape, plan.scope.end)

    # Lookback variants can share the existing engine's benchmark and input checks.
    periods_by_sizing = {}
    candidates = [plan.reference, *plan.variants]
    for candidate in candidates:
        key = (candidate.top_n, candidate.use_market_gate)
        periods_by_sizing.setdefault(key, []).append(candidate.lookback)
    results = {}
    for (top_n, gate), periods in periods_by_sizing.items():
        scope = plan.scope.model_copy(update={"top_n": top_n, "use_market_gate": gate})
        results[(top_n, gate)] = compare_momentum(tape, scope, tuple(periods))

    reference_calendar = None
    outcomes = []
    for candidate in candidates:
        result = results[(candidate.top_n, candidate.use_market_gate)]
        row = {"candidate": candidate.model_dump(mode="json"),
               "changed": [key for key, value in candidate.parameters().items()
                           if plan.reference.parameters()[key] != value]}
        if result["status"] == "data_blocked":
            outcomes.append({**row, "status": "data_blocked", "issues": result["issues"]})
            continue
        arm = result["arms"][str(candidate.lookback)]
        if arm["status"] == "failed":
            outcomes.append({**row, "status": "failed", "reason": arm["reason"]})
            continue
        calendar = [mark["date"] for mark in arm["equity"]]
        if candidate.id == plan.reference.id:
            reference_calendar = calendar
        fills = sum(order["status"] == "simulated_fill" for order in arm["orders"])
        issues = []
        if not fills:
            issues.append("zero_fills")
        if arm["status"] != "complete":
            issues.append("unresolved_valuation")
        if calendar != reference_calendar:
            issues.append("reference_sessions_unavailable_or_different")
        outcomes.append({**row, "status": "diagnostic_only" if issues else "complete", "issues": issues,
                         "fills": fills, "result": arm,
                         "same_pool_benchmark": result["benchmark"]["metrics"]})
    statuses = {row["status"] for row in outcomes}
    status = ("data_blocked" if statuses == {"data_blocked"} else
              "complete" if statuses == {"complete"} else "diagnostic_only")
    report = {"version": 1, "purpose": "engineering", "status": status,
              "registration_sha256": registration["sha256"], "tape_sha256": tape["sha256"],
              "engine": tape["engine"], "reference_id": plan.reference.id, "outcomes": outcomes}
    if plan.statistics is not None:
        report["statistics"] = _audit(plan.statistics, outcomes, reference_calendar)
    return {**report, "sha256": fingerprint(report)}
