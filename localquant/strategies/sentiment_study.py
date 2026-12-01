"""Freeze the same baseline and three alternative rankings before outcomes."""

import hashlib
import json
from datetime import date, datetime

from pydantic import Field

from agents.sentiment_agent import (
    CUTOFF_HOUR, MIN_COVERAGE, MIN_MEMBERS, TREND_SESSIONS, TURNOVER_SESSIONS,
    Contract, DailyInput, compute_groups,
)
from quant.sse_schedule import NOTICE_URL, scheduled_after
from store.timeutil import iso_ts, parse_ts

METHOD = {"version": "sector-sentiment-v1", "cutoff_hour": CUTOFF_HOUR,
          "minimum_coverage": MIN_COVERAGE, "minimum_members": MIN_MEMBERS,
          "trend_sessions": TREND_SESSIONS, "turnover_sessions": TURNOVER_SESSIONS}
ASSESSMENT = {"version": "weekly-frozen-books-v1", "initial_cash": 100_000.0, "holding_sessions": 5}


class StudyPlan(Contract):
    assignment: dict[str, str] = Field(min_length=1, max_length=30)
    top_n: int = Field(ge=1, le=5)
    relative_strength_weight: float = Field(default=1.0, ge=0, le=2)
    relative_strength_cap: float = Field(default=0.05, gt=0, le=0.25)
    sentiment_weight: float = Field(default=0.02, gt=0, le=0.05)


class Baseline(Contract):
    available_at: str
    source: str = Field(min_length=1)
    scores: dict[str, float]
    risk_off: bool = False


def digest(value: dict) -> str:
    payload = json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True).encode()
    return hashlib.sha256(payload).hexdigest()


def register(plan: StudyPlan, *, registered_at: datetime) -> dict:
    if plan.top_n > len(plan.assignment):
        raise ValueError("目标持股数不能超过候选股票数")
    return {"schema_version": 1, "registered_at": iso_ts(registered_at),
            "plan": plan.model_dump(), "plan_sha256": digest(plan.model_dump()),
            "method": METHOD, "assessment": ASSESSMENT}


def decision_digest(report: dict) -> str:
    return digest({key: report[key] for key in (
        "mode", "trade_date", "captured_at", "planned_execution", "protocol", "inputs_sha256", "arms",
    )})


def freeze(today: DailyInput, history: list[DailyInput], baseline: Baseline, protocol: dict, *,
           captured_at: datetime, prospective: bool, calendar_source=None,
           sealed_inputs: bool = False) -> dict:
    plan = StudyPlan.model_validate(protocol["plan"])
    captured_at = parse_ts(iso_ts(captured_at))
    quote_time = parse_ts(today.quote_observed_at)
    baseline_time = parse_ts(baseline.available_at)
    if digest(plan.model_dump()) != protocol["plan_sha256"] or plan.top_n > len(plan.assignment):
        raise ValueError("计划参数与预登记不一致")
    if (baseline_time.date() != today.trade_date
            or (today.membership_basis == "point_in_time" and baseline_time < quote_time)
            or (baseline_time.hour, baseline_time.minute, baseline_time.second) > (CUTOFF_HOUR, 0, 0)):
        raise ValueError("基准评分必须在同一交易日的行情截面之后生成")
    if set(baseline.scores) != set(plan.assignment):
        raise ValueError("三组必须使用与预登记相同的股票池")
    groups = compute_groups(today, history)
    members = {group.id: set(group.codes) for group in today.groups if group.kind != "market"}
    absent = sorted(code for code, group in plan.assignment.items() if code not in members.get(group, ()))
    if absent:
        raise ValueError(f"研究股票缺少已登记的行业或主题归属：{'、'.join(absent)}")

    if prospective:
        if today.membership_basis != "point_in_time":
            raise ValueError("用当前名单回看的截面只能用于预演")
        if protocol.get("method") != METHOD or protocol.get("assessment") != ASSESSMENT:
            raise ValueError("评分规则与预登记版本不一致")
        registered = parse_ts(protocol["registered_at"])
        if registered >= quote_time:
            raise ValueError("需在当日行情到达前预登记研究计划")
        if captured_at.date() != today.trade_date or not quote_time <= baseline_time <= captured_at:
            raise ValueError("前瞻样本只能在当日数据实际可用之后冻结")
        if not sealed_inputs and (captured_at.hour, captured_at.minute, captured_at.second) > (CUTOFF_HOUR, 0, 0):
            raise ValueError("超过 18:00，不能登记为当日的前瞻样本")
        source = calendar_source
        if not source or not source.verified:
            raise ValueError("前瞻登记需要本机核验过的上交所日历")
        day = today.trade_date.isoformat()
        if not source.calendar.contains(day):
            raise ValueError("当前交易日未核验")
        following = scheduled_after(today.trade_date)
        execution_source = NOTICE_URL if following else None
        if not following:
            following = source.calendar.next_trading_day_after(day)
            if not following or not source.coverage.verified_version(day, following, source.version):
                raise ValueError("缺少下一计划交易日的官方安排")
            execution_source = source.version
        if date.fromisoformat(following).isocalendar()[:2] == today.trade_date.isocalendar()[:2]:
            raise ValueError("仅在本周最后一个交易日登记周度对照")
        previous = [value for value in source.calendar.dates if value < day][-TURNOVER_SESSIONS:]
        verified = (len(previous) == TURNOVER_SESSIONS and
                    source.coverage.verified_version(previous[0], day, source.version))
        if not verified or sorted(row.trade_date.isoformat() for row in history)[-TURNOVER_SESSIONS:] != previous:
            raise ValueError("前瞻登记需要连续、已核验的 20 个交易日预热截面")
    else:
        following = None
        execution_source = None

    def ranking(scores: dict) -> dict:
        ordered = sorted(scores, key=lambda code: (-scores[code], code))
        return {"status": "ready", "scores": scores, "ranked": ordered,
                "selected": [] if baseline.risk_off else ordered[:plan.top_n]}

    arms = {"baseline": ranking(baseline.scores)}
    for arm, needs in (("industry_trend", ("relative_strength_5d",)),
                       ("industry_sentiment", ("relative_strength_5d", "sentiment"))):
        missing = [code for code, group in plan.assignment.items()
                   if any(groups[group][field] is None for field in needs)]
        if missing:
            arms[arm] = {"status": "unavailable", "missing_codes": sorted(missing)}
            continue
        cap = plan.relative_strength_cap
        scores = {}
        for code, group in plan.assignment.items():
            stats = groups[group]
            excess = max(-cap, min(cap, stats["relative_strength_5d"]))
            mood = stats["sentiment"] if arm == "industry_sentiment" else 0
            scores[code] = baseline.scores[code] + plan.relative_strength_weight * excess + plan.sentiment_weight * mood
        arms[arm] = ranking(scores)
    inputs = {"market": today.model_dump(mode="json"), "baseline": baseline.model_dump(),
              "history": [row.model_dump(mode="json") for row in sorted(history, key=lambda row: row.trade_date)]}
    report = {
        "schema_version": 1, "mode": "prospective" if prospective else "preview",
        "status": "comparable" if all(arm["status"] == "ready" for arm in arms.values()) else "incomplete",
        "trade_date": today.trade_date.isoformat(), "captured_at": iso_ts(captured_at),
        "planned_execution": following, "planned_execution_source": execution_source,
        "protocol": protocol, "groups": groups, "arms": arms,
        "method": METHOD, "inputs": inputs, "inputs_sha256": digest(inputs),
    }
    report["decision_sha256"] = decision_digest(report)
    return report
