"""Fixed EXP-001 matrix, separate from the frozen all-A benchmark engine."""

from collections import defaultdict
from hashlib import sha256
from math import floor
from pathlib import Path
from statistics import stdev
from typing import Literal

from pydantic import Field, model_validator

from quant import costs
from strategies.action_ledger import Portfolio, fingerprint, total_return_index
from strategies.all_a_benchmark import _orders, source_versions
from strategies.all_a_evidence import (
    EXCHANGES, OPEN, BenchmarkRequest, Day, Evidence, EvidenceSet, Quote, Record, eligible, roster_members,
)
from strategies.all_a_execution import post_security_conversion
from strategies.portfolio_report import _relative, _series, build_portfolio_report
from strategies.weekly_research import Bar, SLIPPAGE_SCENARIO


ENGINE = "localquant-exp001-v1"
MATRIX = {"BASE": (60, 20, 10), "A1": (20, 20, 10), "A2": (120, 20, 10),
          "B1": (60, 10, 10), "B2": (60, 40, 10), "C1": (60, 20, 5), "C2": (60, 20, 20)}
WARMUP = 120
MIN_SESSIONS = 100


class Plan(BenchmarkRequest):
    initial_cash: float = Field(ge=1000, le=100_000_000)
    exclude_st: bool
    decision_cutoff: str = Field(pattern=r"^(?:1[5-9]|2[0-3]):[0-5][0-9]$")
    universe_name: str = Field(min_length=1)
    benchmark_id: str = Field(min_length=1)
    benchmark_basis: Literal["price", "total_return"]
    benchmark_source: Evidence
    reserved_from: Day
    evidence_scope: Literal["sample", "full_market"]
    min_fill_rate: float = Field(gt=0, le=1)

    @model_validator(mode="after")
    def fixed_boundary(self):
        if self.end >= self.reserved_from:
            raise ValueError("EXP-001 开发区间与留出日期重叠")
        return self


class MarketBenchmark(Record):
    index_id: str
    basis: Literal["price", "total_return"]
    bars: dict[Day, Quote]


def source_id() -> str:
    directory = Path(__file__).resolve().parent
    paths = (Path(__file__), directory / "portfolio_report.py")
    return fingerprint({**source_versions(), **{p.name: sha256(p.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
                                               for p in paths}})


def freeze(plan: Plan, evidence: EvidenceSet, benchmark: MarketBenchmark) -> dict:
    if evidence.scope != plan.evidence_scope or benchmark.index_id != plan.benchmark_id or benchmark.basis != plan.benchmark_basis:
        raise ValueError("冻结股票池范围或基准与登记不一致")
    inputs = (evidence.rosters, evidence.statuses, evidence.quotes, evidence.openings, evidence.quote_requests)
    if any(day > plan.end for collection in inputs for rows in collection.values() for day in rows):
        raise ValueError("冻结包含研究截止日之后的证券记录")
    if any(day > plan.end for day in benchmark.bars):
        raise ValueError("冻结包含研究截止日之后的指数报价")
    if any(not item.evidence.visible(plan.end, plan.cutoff_time)
           for item in (*evidence.actions, *evidence.settlements.values(), *evidence.conversions.values())):
        raise ValueError("冻结包含截止时尚未公布的公司行为或退市结算")
    body = {"engine": ENGINE, "sources": source_id(), "matrix": {k: list(v) for k, v in MATRIX.items()},
            "plan": plan.model_dump(mode="json"), "evidence": evidence.model_dump(mode="json"),
            "benchmark": benchmark.model_dump(mode="json")}
    return {**body, "sha256": fingerprint(body)}


def _prepare(data, plan, benchmark):
    issues = []
    calendars = data.calendars
    if any(market not in calendars for market in EXCHANGES):
        return [], {}, {}, [{"check": "calendar_missing"}]
    days = [day for day in calendars[EXCHANGES[0]].sessions if day <= plan.end]
    start = next((i for i, day in enumerate(days) if day >= plan.start), len(days))
    if start < WARMUP or len(days) - start < MIN_SESSIONS:
        return [], {}, {}, [{"check": "shared_window_unqualified", "warmup": start,
                              "evaluation_sessions": len(days) - start,
                              "required_warmup": WARMUP, "required_evaluation_sessions": MIN_SESSIONS}]
    days = days[start - WARMUP:]
    for exchange in EXCHANGES:
        calendar = calendars[exchange]
        if (calendar.start > days[0] or calendar.end < plan.end or
                [day for day in calendar.sessions if days[0] <= day <= plan.end] != days or
                not calendar.evidence.visible(days[WARMUP], plan.cutoff_time)):
            issues.append({"check": "calendar_coverage_unverified", "market": exchange})
        review = data.coverage_review.get(exchange)
        if data.scope == "full_market" and (not review or review.start > plan.start or review.end < plan.end):
            issues.append({"check": "full_universe_coverage_unverified", "market": exchange})
    if issues:
        return days, {}, {}, issues
    for day in days[WARMUP:]:
        bar = benchmark.bars.get(day)
        if (not bar or not bar.visible(day, plan.cutoff_time) or
                bar.evidence.source_url != plan.benchmark_source.source_url):
            issues.append({"check": "index_quote_unverified", "date": day})

    cutoff = plan.cutoff_time
    members_by_day = {day: roster_members(data, day, issues, cutoff) for day in days[WARMUP:]}
    last = {}
    for day, members in members_by_day.items():
        for key in members:
            last[key] = day
    sessions_by_security = {}
    for key, latest in sorted(last.items()):
        identity = data.securities[key]
        earliest = max(days[0], identity.list_date)
        coverage = data.action_coverage.get(key)
        if not coverage or coverage.start > earliest or coverage.end < latest:
            issues.append({"check": "corporate_actions_uncovered", "security": key})
        usable = set()
        for day in days:
            if day < earliest or identity.trading_ended(day, cutoff):
                continue
            status = data.statuses.get(key, {}).get(day)
            bar = data.quotes.get(key, {}).get(day)
            tradable = bar and bar.visible(day, cutoff) and bar.volume > 0
            suspended = status and status.evidence.visible(day, cutoff) and status.suspended
            if suspended and tradable:
                issues.append({"check": "quote_status_conflict", "security": key, "date": day})
            elif tradable and (day not in members_by_day or key not in members_by_day[day]
                              or status and status.evidence.visible(day, cutoff)):
                usable.add(day)
            elif not suspended and (day <= latest or key in members_by_day.get(day, ())):
                issues.append({"check": "quote_or_status_unverified", "security": key, "date": day})
        if usable:
            sessions_by_security[key] = usable
    schedules = {}
    possible_openings = defaultdict(set)
    for arm, (lookback, _, interval) in MATRIX.items():
        schedule = {}
        potentially_held = set()
        for i in range(WARMUP, len(days) - 1, interval):
            day, earlier = days[i], days[i - lookback]
            candidates, excluded, gaps = eligible(data, members_by_day[day], day, earlier, plan.exclude_st, cutoff)
            issues.extend({**item, "arm": arm} for item in gaps)
            if any(key not in sessions_by_security or not {earlier, day} <= sessions_by_security[key] for key in candidates):
                issues.append({"check": "ranking_quote_unverified", "arm": arm, "date": day})
            execution = days[i + 1]
            potentially_held.update(candidates)
            potentially_held.update(
                conversion.target_security for key, conversion in data.conversions.items()
                if key in potentially_held and conversion.effective < execution
                and conversion.evidence.visible(execution, OPEN)
            )
            possible_openings[execution].update(potentially_held)
            schedule[day] = (execution, earlier, sorted(candidates), excluded)
        schedules[arm] = schedule
    for day, codes in sorted(possible_openings.items()):
        for key in sorted(codes):
            if data.securities[key].trading_ended(day, OPEN):
                continue
            opening = data.openings.get(key, {}).get(day)
            if not opening or not opening.visible(day) or (opening.status == "open" and not opening.rule.visible(day, OPEN)):
                issues.append({"check": "opening_or_rule_unverified", "security": key, "date": day})
    return days, schedules, sessions_by_security, issues


def _prices(data, days, sessions_by_security):
    by_day = defaultdict(dict)
    by_security = defaultdict(dict)
    for key, sessions in sessions_by_security.items():
        for day in sorted(sessions):
            quote = data.quotes[key][day]
            by_day[day][key] = quote.close
            by_security[key][day] = Bar(quote.open, quote.close)
    actions = defaultdict(list)
    closing_actions = defaultdict(list)
    for action in data.actions:
        key, ex = action.code, action.ex_date.isoformat()
        record = action.record_date.isoformat()
        if key in by_security and days[0] <= ex <= days[-1]:
            if ex not in days or record >= days[0] and record not in days:
                raise ValueError("公司行为日期与共同交易日历不符")
            if ex > min(by_security[key]):
                actions[key].append(action)
        if key in by_security and days[WARMUP] <= record <= days[-1]:
            closing_actions[record].append(action)
    marks = {key: total_return_index(days, bars, actions[key]) for key, bars in by_security.items()}
    return by_day, marks, closing_actions


def _arm(data, plan, days, schedule, top, prices, scores, actions):
    portfolio = Portfolio(plan.initial_cash, tax_policy="gross")
    orders, equity, decisions, settlements = [], [], [], []
    closes, pending, gaps = {}, {}, set()
    for day in days[WARMUP:]:
        portfolio.open_session(day)
        if day in pending:
            orders.extend(_orders(data, portfolio, day, pending.pop(day)))
        quotes, today_actions = prices[day], actions[day]
        closes.update(quotes)
        portfolio.close_session(day, today_actions)
        unresolved, stale = [], []
        for key, quantity in sorted(portfolio.positions.items()):
            if not quantity:
                continue
            security = data.securities[key]
            if security.trading_ended(day, plan.cutoff_time):
                settlement = data.settlements.get(key)
                if (security.delisted(day, plan.cutoff_time) and settlement and settlement.effective <= day
                        and settlement.evidence.visible(day, plan.cutoff_time)):
                    cash = quantity * settlement.cash_per_share
                    portfolio.credit(cash)
                    portfolio.positions[key] = 0
                    settlements.append({"date": day, "security": key, "cash": cash,
                                        "shares": quantity, "type": "cash_settlement",
                                        "evidence": settlement.evidence.source_sha256})
                else:
                    converted, issue = post_security_conversion(data, portfolio, key, day, quotes,
                                                                today_actions, plan.cutoff_time)
                    if converted:
                        settlements.append(converted)
                    else:
                        unresolved.append(key)
                        if issue:
                            gaps.add(issue)
            elif key not in quotes:
                stale.append(key)
                status = data.statuses.get(key, {}).get(day)
                if not status or not status.suspended or not status.evidence.visible(day, plan.cutoff_time):
                    gaps.add("unverified_valuation")
        mark = portfolio.marks(closes)
        unpriced = sum(portfolio.positions[key] * closes[key] for key in unresolved)
        equity.append({"date": day, **mark, "unresolved_delistings": unresolved, "stale_holdings": stale,
                       "value_excluding_unsettled": mark["value"] - unpriced})
        if day in schedule:
            execution, earlier, candidates, excluded = schedule[day]
            ranked = {key: scores[key][day] / scores[key][earlier] - 1 for key in candidates}
            selected = sorted(ranked, key=lambda key: (-ranked[key], key))[:top]
            budget = max(0, mark["deployable_value"] - unpriced) / top
            targets = {key: floor(budget / closes[key]) for key in selected}
            pending[execution] = targets if selected else {}
            decisions.append({"date": day, "execution_date": execution, "lookback_date": earlier,
                              "scores": ranked, "selected": selected, "excluded": excluded,
                              "budget_per_slot": budget, "target_slots": top,
                              "unfilled_selection_slots": top - len(selected), "targets": targets})
    fills = sum(row["status"] == "simulated_fill" for row in orders)
    if not fills:
        gaps.add("zero_fills")
    elif fills / len(orders) < plan.min_fill_rate:
        gaps.add("insufficient_fill_rate")
    if any(row.get("reason") in ("opening_evidence_unverified", "exchange_rule_unverified") for row in orders):
        gaps.add("unverified_execution")
    if equity[-1]["unresolved_delistings"]:
        gaps.add("unsettled_delisting")
    return {"status": "provisional" if gaps else "complete", "issues": sorted(gaps), "decisions": decisions,
            "fills": fills, "fill_rate": fills / len(orders) if orders else None,
            "orders": orders, "equity": equity, "corporate_actions": portfolio.records, "settlements": settlements}


def _recovery(equity, initial_cash):
    values = [initial_cash, *(row["value"] for row in equity)]
    peak = peak_index = deepest = 0
    worst = 0.0
    trough = None
    for i, value in enumerate(values):
        if value >= peak:
            peak, peak_index = value, i
        drawdown = 1 - value / peak
        if drawdown > worst:
            worst, deepest, trough = drawdown, peak_index, i
    if trough is None:
        return {"status": "no_drawdown", "sessions": 0}
    recovered = next((i for i in range(trough + 1, len(values)) if values[i] >= values[deepest]), None)
    return {"status": "recovered" if recovered is not None else "unrecovered",
            "sessions": recovered - trough if recovered is not None else None,
            "trough": equity[trough - 1]["date"], "elapsed_from_trough": (recovered or len(values) - 1) - trough}


def replay(tape, *, check_only=False):
    plan = Plan.model_validate(tape["plan"])
    evidence = EvidenceSet.model_validate(tape["evidence"])
    benchmark = MarketBenchmark.model_validate(tape["benchmark"])
    if freeze(plan, evidence, benchmark) != tape:
        raise ValueError("EXP-001 归档、矩阵或源码指纹不符")
    days, schedules, quote_days, issues = _prepare(evidence, plan, benchmark)
    result = {"engine": ENGINE, "tape_sha256": tape["sha256"], "status": "data_blocked" if issues else "ready",
              "issues": issues, "matrix": tape["matrix"], "plan": tape["plan"],
              "costs": {"commission_rate": costs.COMMISSION_RATE, "commission_min_cny": costs.COMMISSION_MIN,
                        "slippage": costs.SLIPPAGE_SCENARIOS[SLIPPAGE_SCENARIO],
                        "fee_policy": "versioned_localquant_costs", "dividend_tax_policy": "gross"},
              "evaluation_sessions": max(0, len(days) - WARMUP),
              "schedule_counts": {key: len(value) for key, value in schedules.items()}}
    if issues or check_only:
        return result
    try:
        market = _prices(evidence, days, quote_days)
        arms = {key: _arm(evidence, plan, days, schedules[key], params[1], *market) for key, params in MATRIX.items()}
    except ValueError as exc:
        return {**result, "status": "data_blocked", "issues": [{"check": "ledger_unusable", "detail": str(exc)}]}
    bars = {key: {day: quote.model_dump(mode="json") for day, quote in daily.items()}
            for key, daily in evidence.quotes.items()}
    portfolio = build_portfolio_report({"arms": arms, "initial_cash": plan.initial_cash}, {"data": {"stocks": bars}})
    initial_index = benchmark.bars[days[WARMUP + 1]].open
    index_equity = [{"date": days[WARMUP], "value": initial_index},
                    *({"date": day, "value": benchmark.bars[day].close} for day in days[WARMUP + 1:])]
    index_performance = _series(index_equity, initial_index)
    index_label = f"{benchmark.index_id}:{benchmark.basis}:first_execution_open"
    portfolio.update(benchmark=index_label, benchmark_performance=index_performance)
    for key, metrics in portfolio["arms"].items():
        if "performance" in metrics:
            performance = metrics["performance"]
            performance["daily_std"] = stdev(performance["daily"].values())
            performance["max_drawdown_recovery"] = _recovery(arms[key]["equity"], plan.initial_cash)
            metrics["relative"] = {**_relative(performance, index_performance), "benchmark": index_label}
    complete = all(arm["status"] == "complete" and portfolio["arms"][key]["status"] == "available"
                   for key, arm in arms.items())
    return {**result, "status": "complete" if complete else "provisional",
            "benchmark_id": benchmark.index_id, "benchmark_basis": benchmark.basis,
            "arms": arms, "portfolio_report": portfolio}
