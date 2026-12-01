"""Frozen, price-only cross-sectional momentum comparisons."""

from dataclasses import asdict
from math import floor
from statistics import covariance, variance
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from strategies.action_ledger import Portfolio, fingerprint, read_action_evidence, total_return_index
from strategies.corporate_actions import Disclosure, day, validate_scope
from strategies.research_data import freeze_inputs, restore_inputs
from strategies.research_execution import OpeningOrders, RULE_BOUNDARY, rule_on
from strategies.return_attribution import split_return
from strategies.weekly_research import ReplayData, execution_parameters, weekly_windows
from strategies.historical_pool import check_pool
from strategies.retirement import RetirementLedger, parse_events
from strategies.dividend_tax import POLICY, SOURCE_URL, FIFO_SOURCE_URL, SHARE_SOURCE_URL, SUPPORTED_FROM
from strategies.replay_versions import engine_hint, engine_sources

PERIODS = (20, 60, 120)
ENGINE = "localquant-momentum-v6"


class RuleCoverageError(ValueError):
    def __init__(self, code: str, session: str):
        super().__init__(f"rules_uncovered: {code} {session}")
        self.issue = {"check": "rules_uncovered", "code": code, "date": session}


class MomentumScope(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    stocks: list[str] = Field(min_length=2, max_length=30)
    start: str
    end: str
    initial_cash: float = Field(default=100_000, ge=1000, le=100_000_000, allow_inf_nan=False)
    top_n: int = Field(default=1, ge=1, le=5)
    use_market_gate: bool = False
    minimum_listing_days: int = Field(default=0, ge=0, le=3650)
    exclude_st: bool = False
    board_filter: Literal["all", "main", "star"] = "all"
    tax_policy: Literal["gross", "individual_cash_dividend"] = POLICY


def freeze_tape(data: ReplayData, coverage: dict, provenance: Literal["history", "fixture"],
                *, action_bundle: dict | None = None, fixture_actions: list[Disclosure] | None = None,
                pool_bundle: dict | None = None, lifecycle: list[dict] | None = None) -> dict:
    if provenance == "history" and fixture_actions is not None:
        raise ValueError("历史研究须引用已冻结的公司行为证据")
    frozen = {"engine": ENGINE, "data": freeze_inputs(data), "coverage": coverage, "provenance": provenance,
              "engine_sources": engine_sources(),
              "action_bundle": action_bundle,
              "fixture_actions": [item.model_dump(mode="json") for item in fixture_actions or []]}
    if pool_bundle is not None:
        frozen["pool_bundle"] = pool_bundle
    if lifecycle is not None:
        frozen["lifecycle"] = lifecycle
    return {**frozen, "sha256": fingerprint(frozen)}


def _detail(tape: dict, scope: MomentumScope) -> tuple[ReplayData, list[Disclosure], dict, list[dict], dict | None]:
    if tape["engine"] != ENGINE:
        raise ValueError(engine_hint(tape["engine"], ENGINE))
    if tape.get("sha256") != fingerprint({k: v for k, v in tape.items() if k != "sha256"}):
        raise ValueError("冻结行情版本或指纹不符")
    if tape.get("engine_sources") != engine_sources():
        raise ValueError("冻结引擎源代码指纹不一致")
    if tape["provenance"] not in ("history", "fixture"):
        raise ValueError("未知的冻结资料类型")
    if tape["provenance"] == "history" and tape["fixture_actions"]:
        raise ValueError("历史资料中不能包含演练公司行为")
    validate_scope(scope.stocks, scope.start, scope.end)
    if scope.start >= scope.end or scope.top_n > len(scope.stocks):
        raise ValueError("实验日期或目标股数无效")
    data = restore_inputs(tape["data"])
    if data.days != sorted(set(data.days)) or any(day(session) != session for session in data.days):
        raise ValueError("冻结的交易日历重复或乱序")
    issues: list[dict] = []
    if set(data.stocks) != set(scope.stocks):
        raise ValueError("冻结行情与预登记股票池不一致")
    if not data.days or data.days[0] > scope.start or data.days[-1] < scope.end:
        # End may be a weekend, but only an independently frozen coverage range can allow it.
        scope_end = tape["coverage"].get("requested_end")
        if not data.days or data.days[0] > scope.start or not scope_end or scope_end < scope.end:
            issues.append({"check": "research_range_uncovered"})
    warmup = [session for session in data.days if session < scope.start][-max(PERIODS):]
    sessions = [session for session in data.days if scope.start <= session <= scope.end]
    if scope.tax_policy == POLICY and scope.start < SUPPORTED_FROM:
        issues.append({"check": "tax_rules_uncovered", "supported_from": SUPPORTED_FROM, "start": scope.start})
    needed = warmup + sessions
    replay_data = ReplayData(needed, data.stocks, data.index, [], [])
    pool = None
    if "pool_bundle" in tape:
        pool, pool_issues = check_pool(tape["pool_bundle"], replay_data, scope.stocks, scope.start,
                                      minimum_listing_days=scope.minimum_listing_days,
                                      exclude_st=scope.exclude_st, board_filter=scope.board_filter)
        issues.extend(pool_issues)
    elif scope.minimum_listing_days or scope.exclude_st or scope.board_filter != "all":
        issues.append({"check": "historical_pool_required_for_eligibility_filters"})
    lifecycle = parse_events(tape["lifecycle"], scope.stocks) if "lifecycle" in tape else None
    retirement = RetirementLedger(lifecycle) if lifecycle is not None else None
    if len(warmup) < max(PERIODS):
        issues.append({"check": "insufficient_warmup", "available": len(warmup), "required": max(PERIODS)})
    if len(weekly_windows(needed, scope.start)) < 2:
        issues.append({"check": "insufficient_decisions"})
    if tape["provenance"] == "history" and not tape["coverage"].get("calendar_coverage"):
        issues.append({"check": "unverified_calendar"})
    missing_index = sorted(set(needed) - data.index.keys())
    if missing_index:
        issues.append({"check": "index_missing", "dates": missing_index})
    confirmed = {code: set(tape["coverage"].get("stocks", {}).get(code, {}).get("confirmed_suspensions", []))
                 for code in scope.stocks}
    for code in sorted(scope.stocks):
        bars = data.stocks[code]
        required = needed if pool is None else [session for session in sessions
                    if session in pool and code in pool[session]["eligible"]]
        known_retired = {session for session in required if retirement and
                         retirement.order_rule(code, session, "sell")[0] in ("security_delisted", "retirement_trading_ended")}
        missing = sorted(set(required) - bars.keys() - confirmed[code] - known_retired)
        if missing:
            issues.append({"check": "quote_missing", "code": code, "dates": missing})
        if pool is None and len(set(warmup) & bars.keys()) < 5:
            issues.append({"check": "insufficient_listing_history", "code": code})
        uncovered = [session for session in sessions if rule_on(code, session) is None]
        if uncovered:
            issues.append({"check": "rules_uncovered", "code": code, "date": uncovered[0],
                           "dates": uncovered,
                           "supported_from": "2025-01-01"})
        if code.startswith("60"):
            missing_status = [date for date in sessions if date < RULE_BOUNDARY and date in bars
                              and bars[date].risk_warning is None]
            if missing_status:
                issues.append({"check": "unknown_historical_risk_warning", "code": code, "dates": missing_status})
    actions = []
    if needed and tape["action_bundle"] is not None:
        actions, action_issues = read_action_evidence(tape["action_bundle"], scope.stocks, needed[0], scope.end)
        issues.extend(action_issues)
    elif tape["provenance"] == "fixture":
        actions = [Disclosure.model_validate(row) for row in tape["fixture_actions"]]
        actions = [action for action in actions if needed and needed[0] <= action.ex_date.isoformat() <= scope.end]
    else:
        issues.append({"check": "missing_action_evidence"})
    for action in actions:
        if action.code not in scope.stocks or action.ex_date.isoformat() not in needed:
            issues.append({"check": "action_calendar_or_security_mismatch", "code": action.code})
        if action.record_date.isoformat() >= scope.start and action.record_date.isoformat() not in sessions:
            issues.append({"check": "unverified_record_session", "code": action.code})
        if action.share_effective_date and scope.start <= action.share_effective_date.isoformat() <= scope.end and (
            action.share_effective_date.isoformat() not in sessions
        ):
            issues.append({"check": "unverified_share_delivery_session", "code": action.code})
        ex = action.ex_date.isoformat()
        if ex in sessions and action.code in data.stocks:
            bar = data.stocks[action.code].get(ex)
            if not bar or bar.reference_close is None:
                issues.append({"check": "missing_ex_date_reference", "code": action.code, "date": ex})
    return replay_data, actions, confirmed, issues, pool


def _metrics(equity: list[dict], orders: list[dict], initial: float, data: ReplayData) -> dict:
    index_returns = []
    previous_index = data.index[equity[0]["date"]].open
    for mark in equity:
        index_close = data.index[mark["date"]].close
        index_returns.append(index_close / previous_index - 1)
        previous_index = index_close

    def risk(column: str) -> dict:
        high, previous, drawdown = initial, initial, 0.0
        daily = []
        for mark in equity:
            value = mark[column]
            high = max(high, value)
            drawdown = max(drawdown, 1 - value / high)
            daily.append({"date": mark["date"], "return": value / previous - 1 if previous > 0 else None})
            previous = value
        values = [row["return"] for row in daily]
        beta = (covariance(values, index_returns) / variance(index_returns)
                if len(values) >= 20 and all(value is not None for value in values)
                and variance(index_returns) > 0 else None)
        return {"net_return": equity[-1][column] / initial - 1,
                "max_drawdown": drawdown, "market_beta": beta, "daily_returns": daily}

    including = risk("value")
    excluding = risk("value_excluding_unsettled")
    fills = [row for row in orders if row["status"] == "simulated_fill"]
    result = split_return(orders, including["net_return"], initial, data.stocks)
    return {**result, "max_drawdown": excluding["max_drawdown"],
            "net_return_valuation_basis": "including_unsettled",
            "risk_valuation_basis": "excluding_unsettled",
            "risk_by_valuation": {"including_unsettled": including, "excluding_unsettled": excluding},
            "turnover": sum(row["price"] * row["quantity"] for row in fills) / initial,
            "fill_rate": len(fills) / len(orders) if orders else None,
            "market_beta": excluding["market_beta"],
            "industry_concentration": None}


def _simulate(data: ReplayData, scope: MomentumScope, actions: list[Disclosure], confirmed: dict,
              adjusted: dict, lookback: int | None, pool: dict | None = None, lifecycle: list | None = None,
              dynamic_benchmark: bool = False) -> dict:
    days = data.days
    first = next(value for value in days if value >= scope.start)
    windows = weekly_windows(days, scope.start)
    actions_by_ex = {(action.code, action.ex_date.isoformat()) for action in actions}
    portfolio = Portfolio(scope.initial_cash, tax_policy=scope.tax_policy)
    retirement = RetirementLedger(lifecycle) if lifecycle is not None else None
    orders, equity, decisions = [], [], []
    closes = {}
    current = None
    benchmark_codes = sorted(scope.stocks) if pool is None else pool[first]["eligible"]
    benchmark_budget = scope.initial_cash / max(1, len(benchmark_codes))

    def freeze_targets(codes: list[str], execution_day: str, budget: float) -> tuple[dict, dict]:
        prices = {code: closes[code] for code in codes if code in closes}
        targets = {}
        for code in codes:
            rule = rule_on(code, execution_day)
            if rule is None:
                raise RuleCoverageError(code, execution_day)
            if code in prices:
                targets[code] = rule.target(floor(budget / prices[code]))
        return prices, targets

    for idx, session in enumerate(days):
        if session < first:
            closes.update({code: bars[session].close for code, bars in data.stocks.items() if session in bars})
            continue
        portfolio.open_session(session)
        if (lookback is None and session == first) or (current and current["execution_date"] == session):
            opening = OpeningOrders(session)
            if lookback is None and session == first:
                prices, targets = freeze_targets(benchmark_codes, session, benchmark_budget)
            else:
                prices, targets = current["sizing_prices"], current["targets"]
            for side in ("sell", "buy"):
                for code in sorted(set(targets) | portfolio.positions.keys()):
                    difference = targets.get(code, 0) - portfolio.positions.get(code, 0)
                    quantity = difference if side == "buy" else -difference
                    if side == "buy":
                        quantity = max(0, quantity - max(0, portfolio.pending_shares(code)))
                    if side == "buy" and lookback is None and session == first and difference == 0:
                        quantity = floor(benchmark_budget / prices[code])
                    if quantity > 0:
                        orders.append(opening.execute(
                            portfolio, code, side, quantity, days[idx - 1], data.stocks[code],
                            ex_date=(code, session) in actions_by_ex, suspended=session in confirmed[code],
                            cash_limit=benchmark_budget if lookback is None and session == first else None,
                            retirement=retirement,
                        ))
                        orders[-1]["sizing_price"] = prices.get(code)
        closes.update({code: bars[session].close for code, bars in data.stocks.items() if session in bars})
        portfolio.close_session(session, actions)
        if retirement:
            retirement.close_session(session, portfolio)
        mark = portfolio.marks(closes)
        if retirement:
            mark["unsettled_delisted"] = retirement.unresolved(session, portfolio.positions)
            mark["unsettled_conversions"] = list(retirement.converted)
            mark["unsettled_conversion_value_included"] = 0.0
            mark["unsettled_conversion_valuation"] = "unknown" if retirement.converted else "not_applicable"
        if pool is not None:
            mark["unresolved_pool_exits"] = sorted(code for code, shares in portfolio.positions.items()
                if shares and code not in pool[session]["eligible"] and session not in data.stocks[code])
        unresolved = set(mark.get("unsettled_delisted", [])) | set(mark.get("unresolved_pool_exits", []))
        unsettled_positions = [{"code": code, "quantity": portfolio.positions.get(code, 0),
                                "valuation_price": closes.get(code),
                                "provisional_value": portfolio.positions.get(code, 0) * closes.get(code, 0)}
                               for code in sorted(unresolved)]
        unsettled_value = sum(row["provisional_value"] for row in unsettled_positions)
        unsettled_shares = sum(portfolio.pending_shares(code) * closes.get(code, 0) for code in unresolved)
        mark.update(unsettled_positions=unsettled_positions, unsettled_position_value=unsettled_value,
                    value_excluding_unsettled=mark["value"] - unsettled_value - unsettled_shares)
        mark["deployable_value"] -= unsettled_value
        equity.append({"date": session, **mark, "stale_codes": sorted(
            code for code, shares in portfolio.positions.items() if shares and session not in data.stocks[code]
        )})
        if (lookback is None and not dynamic_benchmark) or idx not in windows:
            continue
        older = days[idx - lookback] if lookback is not None else session
        candidates = sorted(adjusted) if pool is None else pool[session]["eligible"]
        if retirement:
            candidates = [code for code in candidates if not retirement.unresolved(session, {code: 1})
                          and code not in retirement.settled]
        missing = sorted(code for code in candidates if session not in adjusted[code] or older not in adjusted[code])
        current = None
        if missing and pool is None:
            decisions.append({"date": session, "status": "skipped", "missing_rank_codes": missing})
            continue
        scores = {code: adjusted[code][session] / adjusted[code][older] - 1
                  for code in candidates if code not in missing}
        if pool is not None and any(portfolio.positions.get(code, 0) for code in missing):
            decisions.append({"date": session, "status": "skipped", "missing_rank_codes": missing,
                              "pool": pool[session]})
            continue
        risk_off = scope.use_market_gate and data.index[session].close < data.index[days[idx - 20]].close
        if dynamic_benchmark:
            selected = sorted(scores)
        else:
            selected = [] if risk_off else sorted(scores, key=lambda code: (-scores[code], code))[:scope.top_n]
        execution_day = days[windows[idx]]
        divisor = max(1, len(selected)) if dynamic_benchmark else scope.top_n
        prices, targets = freeze_targets(selected, execution_day, max(0, mark["deployable_value"]) / divisor)
        current = {"date": session, "execution_date": execution_day, "status": "ready",
                   "scores": scores, "selected": selected, "sizing_prices": prices, "targets": targets}
        current["sizing_budget"] = mark["deployable_value"]
        if pool is not None:
            current.update(pool=pool[session], missing_rank_codes=missing)
        decisions.append(current)
    result = {"orders": orders, "equity": equity, "decisions": decisions,
              "corporate_actions": portfolio.records, "metrics": _metrics(equity, orders, scope.initial_cash, data)}
    tax = portfolio.dividend_tax
    result["tax"] = {"policy": scope.tax_policy, "basis": "gross_dividend" if scope.tax_policy == "gross" else "cash_and_reviewed_share_dividend_fifo_sale_day_proxy",
                     "assessed": float(tax.assessed), "paid": portfolio.tax_paid, "payable": portfolio.tax_debt,
                     "gross_entitled": float(tax.gross_entitled) if scope.tax_policy == POLICY else None,
                     "share_taxable_entitled": float(tax.share_taxable_entitled) if scope.tax_policy == POLICY else None,
                     "unknown_share_events": tax.unknown_share_events,
                     "unresolved_sold_taxable_base": float(tax.unresolved_taxable_base),
                     "unresolved_remaining_taxable_base": float(tax.unknown_remaining_basis()),
                     "remaining_lots": {code: [asdict(lot) | {
                         "cash_dividends_per_share": str(lot.cash_dividends_per_share),
                         "share_taxable_per_share": str(lot.share_taxable_per_share)} for lot in lots]
                         for code, lots in tax.lots.items()},
                     "potential_tax_if_remaining_sold": float(tax.potential_tax(equity[-1]["date"])) if scope.tax_policy == POLICY else None,
                     "limitations": sorted(tax.limitations), "records": tax.records}
    if scope.tax_policy == POLICY:
        result["tax"]["source_urls"] = [SOURCE_URL, FIFO_SOURCE_URL, SHARE_SOURCE_URL]
        result["metrics"]["dividend_tax_cny"] = float(tax.assessed)
        result["metrics"]["return_before_dividend_tax"] = result["metrics"]["net_return"] + float(tax.assessed) / scope.initial_cash
        result["metrics"]["gross_return"] += float(tax.assessed) / scope.initial_cash
    result["metrics"]["net_return_including_unsettled"] = result["metrics"]["net_return"]
    result["metrics"]["net_return_excluding_unsettled"] = equity[-1]["value_excluding_unsettled"] / scope.initial_cash - 1
    if retirement or pool is not None:
        result["provisional_mark_days"] = [row["date"] for row in equity if row.get("unsettled_delisted")
                                          or row.get("unsettled_conversions") or row.get("unresolved_pool_exits")]
        result["unresolved_exit"] = bool(equity[-1].get("unsettled_delisted") or
                                         equity[-1].get("unsettled_conversions") or
                                         equity[-1].get("unresolved_pool_exits"))
        if result["unresolved_exit"]:
            result["valuation_status"] = "provisional_unsettled_exit"
    if retirement:
        result["retirement_records"] = retirement.records
    return result


def compare_momentum(tape: dict, scope: MomentumScope, periods: tuple[int, ...] = PERIODS,
                     *, require_reviewed_pool: bool = False) -> dict:
    if not periods or len(set(periods)) != len(periods) or set(periods) - set(PERIODS):
        raise ValueError("回看候选须来自 20、60、120 日且不能重复")
    data, actions, confirmed, issues, pool = _detail(tape, scope)
    digest = tape["sha256"]
    base = {"engine": ENGINE, "tape_sha256": digest, "provenance": tape["provenance"],
            "scope": scope.model_dump(mode="json"), "periods": list(periods)}
    if pool is not None:
        base["pool_policy"] = "previous_session_day_end"
        base["historical_pool"] = pool
        reviewed = bool(pool) and all(row.get("availability_basis") == "reviewed_historical_publication"
                                      and row["source_status"] == "ready" for row in pool.values())
        base["pool_qualification"] = ("reviewed_historical_roster_restricted_scope" if reviewed
                                      else "restricted_scope_day_scoped_reconstruction")
        if require_reviewed_pool and not reviewed:
            issues.append({"check": "historical_roster_publication_unverified"})
    elif require_reviewed_pool:
        issues.append({"check": "missing_historical_pool"})
    lifecycle = parse_events(tape["lifecycle"], scope.stocks) if "lifecycle" in tape else None
    if issues:
        return {**base, "status": "data_blocked", "issues": issues}
    first = next(session for session in data.days if session >= scope.start)
    execution = execution_parameters(scope.stocks)
    fees = {key: execution[key] for key in ("slippage", "commission", "transfer_fee", "stamp_duty")}
    try:
        rules = {}
        for session in data.days:
            if session < first:
                continue
            rules[session] = {}
            for code in sorted(scope.stocks):
                rule = rule_on(code, session)
                if rule is None:
                    raise RuleCoverageError(code, session)
                rules[session][code] = asdict(rule)
        adjusted = {code: total_return_index(data.days, data.stocks[code], [a for a in actions if a.code == code])
                    for code in sorted(scope.stocks)}
        benchmark = _simulate(data, scope, actions, confirmed, adjusted, None, pool, lifecycle,
                              dynamic_benchmark=pool is not None)
        buy_hold = (_simulate(data, scope, actions, confirmed, adjusted, None, pool, lifecycle)
                    if pool is not None else None)
    except RuleCoverageError as exc:
        return {**base, "status": "data_blocked", "issues": [exc.issue]}
    except ValueError as exc:
        return {**base, "status": "data_blocked", "issues": [{"check": "action_or_benchmark_unusable",
                                                              "reason": str(exc)}]}
    filled_benchmark_codes = {row["code"] for row in benchmark["orders"]
                              if row["date"] == first and row["status"] == "simulated_fill"}
    benchmark_codes = scope.stocks if pool is None else pool[first]["eligible"]
    benchmark["missing_entries"] = sorted(set(benchmark_codes) - filled_benchmark_codes)
    baseline = (None if not benchmark_codes or benchmark["missing_entries"] or benchmark.get("unresolved_exit")
                else benchmark["metrics"]["net_return"])
    arms = {}
    for lookback in periods:
        try:
            result = _simulate(data, scope, actions, confirmed, adjusted, lookback, pool, lifecycle)
        except RuleCoverageError as exc:
            return {**base, "status": "data_blocked", "issues": [exc.issue]}
        except ValueError as exc:
            arms[str(lookback)] = {"status": "failed", "reason": str(exc)}
            continue
        result["metrics"]["excess_vs_pool"] = (result["metrics"]["net_return"] - baseline
                                              if baseline is not None and not result.get("unresolved_exit") else None)
        eligible = sum(row["status"] == "ready" for row in result["decisions"])
        result["metrics"]["eligible_decisions"] = eligible
        result["metrics"]["decision_coverage"] = eligible / len(result["decisions"])
        arms[str(lookback)] = {"status": "provisional" if result.get("unresolved_exit") else "complete", **result}
    return {**base, "status": "complete", "execution_rules": rules, "fees": fees, "benchmark": benchmark,
            **({"benchmark_buy_hold": buy_hold, "benchmark_policy": "weekly_dynamic_equal_weight"} if pool is not None else {}),
            "market_filter_lookback": 20, "arms": arms}
