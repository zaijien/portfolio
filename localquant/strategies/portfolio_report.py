"""Comparable performance and execution diagnostics from archived books."""

from collections import Counter, defaultdict, deque
from math import fsum, isfinite, sqrt
from statistics import correlation, covariance, mean, stdev, variance


VERSION = 1
SESSIONS_PER_YEAR = 252
MIN_RISK = 20
MIN_TAIL = 100
MIN_BENCHMARK = 30
IMPACT_BPS = (5, 10)


def _series(equity: list[dict], capital: float) -> dict:
    previous = peak = capital
    worst = longest = underwater = 0
    daily, monthly = {}, {}
    for row in equity:
        value, day = row["value"], row["date"]
        daily[day] = value / previous - 1
        monthly.setdefault(day[:7], {"start": day, "opening_nav": previous})
        monthly[day[:7]].update(end=day, closing_nav=value)
        peak = max(value, peak)
        worst = max(worst, 1 - value / peak)
        underwater = underwater + 1 if value < peak else 0
        longest = max(longest, underwater)
        previous = value
    changes = list(daily.values())
    count = len(changes)
    result = {
        "observations": count, "net_return": previous / capital - 1,
        "annualized_return": None, "annualized_volatility": None, "sharpe": None, "calmar": None,
        "max_drawdown": worst, "longest_drawdown_sessions": longest, "current_drawdown_sessions": underwater,
        "var_95": None, "es_95": None, "lag1_autocorrelation": None,
        "positive_day_rate": sum(change > 0 for change in changes) / count,
        "daily": daily, "monthly": {month: {**row, "return": row["closing_nav"] / row["opening_nav"] - 1}
                                    for month, row in monthly.items()},
        "unavailable": {},
    }
    unavailable = result["unavailable"]
    if count >= MIN_RISK:
        annualized = (previous / capital) ** (SESSIONS_PER_YEAR / count) - 1
        volatility = stdev(changes)
        result.update(annualized_return=annualized, annualized_volatility=volatility * sqrt(SESSIONS_PER_YEAR),
                      sharpe=mean(changes) / volatility * sqrt(SESSIONS_PER_YEAR) if volatility else None,
                      calmar=annualized / worst if worst else None)
        if not volatility:
            unavailable["sharpe"] = "zero_volatility"
        if not worst:
            unavailable["calmar"] = "zero_drawdown"
        left, right = changes[:-1], changes[1:]
        if min(left) != max(left) and min(right) != max(right):
            result["lag1_autocorrelation"] = correlation(left, right)
    else:
        unavailable["annualized_metrics"] = "insufficient_sessions"
    if count >= MIN_TAIL:
        losses = sorted((-value for value in changes), reverse=True)[:(count + 19) // 20]
        result.update(var_95=losses[-1], es_95=mean(losses))
    else:
        unavailable["var_95_es_95"] = "insufficient_sessions"
    return result


def _relative(portfolio: dict, benchmark: dict) -> dict:
    daily, base = portfolio["daily"], benchmark["daily"]
    if list(daily) != list(base):
        return {"status": "unaligned_sessions"}
    result = {"status": "available", "observations": len(daily),
              "excess_return": portfolio["net_return"] - benchmark["net_return"],
              "annualized_excess": (None if portfolio["annualized_return"] is None or benchmark["annualized_return"] is None
                                    else portfolio["annualized_return"] - benchmark["annualized_return"]),
              "daily_excess": {day: value - base[day] for day, value in daily.items()},
              "monthly_excess": {month: row["return"] - benchmark["monthly"][month]["return"]
                                 for month, row in portfolio["monthly"].items()},
              "alpha_annualized": None, "beta": None, "correlation": None}
    x, y = list(base.values()), list(daily.values())
    if len(x) < MIN_BENCHMARK or max(x) == min(x):
        return {**result, "regression_unavailable": "insufficient_sessions" if len(x) < MIN_BENCHMARK else "zero_benchmark_variance"}
    beta = covariance(x, y) / variance(x)
    return {**result, "alpha_annualized": (mean(y) - beta * mean(x)) * SESSIONS_PER_YEAR,
            "beta": beta, "correlation": correlation(x, y) if min(y) != max(y) else None}


def _realized(fills: list[dict], lifecycle: bool) -> dict:
    if lifecycle:
        return {"status": "corporate_action_or_settlement"}
    books = defaultdict(deque)
    realized = []
    for row in fills:
        lots = books[row["code"]]
        quantity, price, fees = row["quantity"], row["price"], row["fees"]
        if row["side"] == "buy":
            lots.append([quantity, price + fees / quantity])
            continue
        proceeds = quantity * price - fees
        while quantity and lots:
            shares, unit_cost = lots[0]
            matched = min(quantity, shares)
            proceeds -= matched * unit_cost
            quantity -= matched
            if matched == shares:
                lots.popleft()
            else:
                lots[0][0] -= matched
        if quantity:
            return {"status": "unmatched_sale"}
        realized.append(proceeds)
    if not realized:
        return {"status": "no_closed_sell"}
    wins = [value for value in realized if value > 1e-8]
    losses = [value for value in realized if value < -1e-8]
    return {"status": "available", "closed_sell_orders": len(realized), "win_rate": len(wins) / len(realized),
            "average_win_cny": mean(wins) if wins else None, "average_loss_cny": mean(losses) if losses else None,
            "expected_pnl_per_sell_cny": mean(realized)}


def _transactions(arm: dict, bars: dict, capital: float) -> tuple[dict, list[dict]]:
    orders = arm.get("orders", [])
    fills = [row for row in orders if row["status"] == "simulated_fill"]
    fees = fsum(row["fees"] for row in fills)
    turnover = fsum(row["price"] * row["quantity"] for row in fills)
    slippage = []
    for row in fills:
        opening = row.get("opening_price") or bars.get(row["code"], {}).get(row["date"], {}).get("open")
        if opening:
            direction = 1 if row["side"] == "buy" else -1
            slippage.append(direction * (row["price"] - opening) * row["quantity"])
    result = {
        "submitted": len(orders), "filled": len(fills), "fill_rate": len(fills) / len(orders) if orders else None,
        "blocked_by_reason": dict(Counter(row.get("reason", "unspecified") for row in orders if row["status"] != "simulated_fill")),
        "executed_notional_cny": turnover, "two_way_turnover_on_initial_cash": turnover / capital,
        "explicit_fees_cny": fees, "slippage_cny": fsum(slippage) if len(slippage) == len(fills) else None,
        "slippage_observations": len(slippage),
        "dividend_tax_paid_cny": arm.get("tax", {}).get("paid"),
        "dividend_tax_payable_cny": arm.get("tax", {}).get("payable"),
        "realized_sell": _realized(fills, bool(arm.get("corporate_actions") or arm.get("settlements"))),
        "market_impact": {"status": "scenario_only", "cost_cny_by_bps": {
            str(bps): turnover * bps / 10_000 for bps in IMPACT_BPS}},
        "opening_volume_participation": {"status": "no_opening_volume"},
    }
    return result, fills


def _exposure(equity: list[dict], fills: list[dict], bars: dict) -> dict:
    by_day = defaultdict(list)
    for row in fills:
        by_day[row["date"]].append(row)
    positions = Counter()
    invested = []
    weights = {}
    for row in equity:
        day = row["date"]
        for order in by_day[day]:
            positions[order["code"]] += order["quantity"] * (1 if order["side"] == "buy" else -1)
        held = row.get("positions", positions)
        active = {code: shares for code, shares in held.items() if shares}
        marks = {code: bars.get(code, {}).get(day, {}).get("close") for code in active}
        if any(mark is None for mark in marks.values()):
            return {"status": "missing_position_mark"}
        weights = {code: shares * marks[code] / row["value"] for code, shares in active.items()}
        invested.append(fsum(weights.values()))
    total = invested[-1]
    return {"status": "available", "average_stock_weight": mean(invested), "last_stock_weight": total,
            "last_weights": weights, "largest_stock_weight": max(weights.values(), default=0),
            "stock_hhi": fsum((weight / total) ** 2 for weight in weights.values()) if total else None,
            "industry": {"status": "no_point_in_time_classification"}, "market_cap": {"status": "no_point_in_time_market_cap"}}


def _report_arm(arm: dict, capital: float, bars: dict) -> dict:
    equity = arm.get("equity", [])
    if not equity:
        return {"status": "no_equity"}
    transactions, fills = _transactions(arm, bars, capital)
    outcome = {"trades": transactions}
    authoritative = arm.get("status", "complete") == "complete" and not arm.get("unresolved_exit")
    usable = all(row.get("value", 0) > 0 and isfinite(row["value"]) and not
                 (row.get("stale_codes") or row.get("stale_mark") or row.get("stale_holdings") or
                  row.get("unsettled_positions") or row.get("unresolved_delistings")) for row in equity)
    days = [row["date"] for row in equity]
    if not authoritative or not usable or days != sorted(set(days)):
        return {**outcome, "status": "unqualified_equity"}
    performance = _series(equity, capital)
    if transactions["slippage_cny"] is not None:
        performance["gross_return_same_fills"] = performance["net_return"] + (
            transactions["explicit_fees_cny"] + transactions["slippage_cny"]) / capital
    else:
        performance["unavailable"]["gross_return_same_fills"] = "missing_opening_reference"
    return {**outcome, "status": "available" if fills else "cash_only", "performance": performance,
            "exposure": _exposure(equity, fills, bars)}


def build_portfolio_report(report: dict, inputs: dict) -> dict:
    capital = report["initial_cash"]
    frozen = inputs.get("data") or report.get("frozen_inputs") or {}
    bars = frozen.get("stocks", {})
    source_arms = report.get("arms", {})
    benchmark, benchmark_name = None, None
    if all_a := report.get("all_a_momentum"):
        bars = inputs["all_a_tape"]["evidence"]["quotes"]
        source_arms = {"momentum": all_a["momentum"]} if "momentum" in all_a else {}
        benchmark = all_a.get("benchmark")
        benchmark_name = "same_eligible_pool_equal_weight"
    elif history := report.get("historical_momentum"):
        benchmark = history.get("benchmark")
        benchmark_name = history.get("benchmark_policy", "historical_pool_equal_weight")
        if benchmark and benchmark.get("missing_entries"):
            benchmark = None
    arms = {name: _report_arm(arm, capital, bars) for name, arm in source_arms.items()}
    base = _report_arm(benchmark, capital, bars) if benchmark else None
    for arm in arms.values():
        if "performance" not in arm:
            continue
        baseline = base
        if benchmark_name is None:
            # Price-index benchmark acquires exposure at the first archived opening.
            index = frozen.get("index", {})
            days = list(arm["performance"]["daily"])
            first = days[0]
            if all(day in index and index[day].get("close", 0) > 0 for day in days) and index[first].get("open", 0) > 0:
                baseline = {"performance": _series(
                    [{"date": day, "value": index[day]["close"]} for day in days], index[first]["open"])}
                arm["relative"] = {**_relative(arm["performance"], baseline["performance"]),
                                   "benchmark": "price_index_first_open"}
                continue
        if baseline and "performance" in baseline:
            arm["relative"] = {**_relative(arm["performance"], baseline["performance"]), "benchmark": benchmark_name}
        else:
            arm["relative"] = {"status": "benchmark_unavailable", "benchmark": benchmark_name}
    return {"version": VERSION, "arms": arms, "benchmark": benchmark_name,
            "method": {"sessions_per_year": SESSIONS_PER_YEAR, "risk_free_rate": 0,
                       "min_risk_sessions": MIN_RISK, "min_tail_sessions": MIN_TAIL,
                       "min_benchmark_sessions": MIN_BENCHMARK, "tail_confidence": 0.95,
                       "tail_horizon_sessions": 1, "tail_method": "historical_worst_tail",
                       "frequency": "session_close", "turnover_base": "initial_cash",
                       "gross_basis": "same_fills_add_back_explicit_fees_and_opening_slippage"}}
