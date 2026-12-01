"""Evaluate locked sector picks over one completed holding window."""

from math import isfinite

from agents.sentiment_agent import CUTOFF_HOUR
from store.timeutil import iso_ts, parse_ts
from strategies.sentiment_study import ASSESSMENT, StudyPlan, decision_digest, digest
from strategies.weekly_research import Bar, ReplayData, StrategyRules, execution_parameters, run_weekly

ARMS = ("baseline", "industry_trend", "industry_sentiment")


def settlement_window(source, day: str) -> list[str]:
    if not source.verified or not source.calendar.contains(day):
        raise ValueError("调仓日需要已核验交易日历")
    following = [value for value in source.calendar.dates if value > day][:ASSESSMENT["holding_sessions"]]
    if len(following) != ASSESSMENT["holding_sessions"] or not source.coverage.verified_version(
        day, following[-1], source.version,
    ):
        raise ValueError("持有窗口未走完，或交易日历尚未核验")
    return [day, *following]


def _price_bars(rows: dict, days: list[str]) -> dict[str, Bar]:
    output = {}
    for day in days:
        row = rows.get(day)
        if row is None or row.get("date") != day:
            continue
        try:
            open_price, close_price = float(row["open"]), float(row["close"])
        except (KeyError, TypeError, ValueError):
            continue
        if all(isfinite(value) and value > 0 for value in (open_price, close_price)):
            output[day] = Bar(open_price, close_price)
    return output


def settle(snapshot: dict, outcomes: dict, calendar_source, *, settled_at) -> dict:
    if snapshot["mode"] not in ("preview", "prospective"):
        raise ValueError("未知研究模式")
    if (digest(snapshot["inputs"]) != snapshot["inputs_sha256"]
            or decision_digest(snapshot) != snapshot.get("decision_sha256")):
        raise ValueError("冻结决策或输入指纹不一致")
    protocol = snapshot["protocol"]
    plan = StudyPlan.model_validate(protocol["plan"])
    if protocol.get("assessment") != ASSESSMENT or digest(plan.model_dump()) != protocol["plan_sha256"]:
        raise ValueError("结算规则或参数与预登记不一致")
    day = snapshot["trade_date"]
    days = settlement_window(calendar_source, day)
    observed = parse_ts(outcomes["received_at"])
    if observed > settled_at or observed.date().isoformat() < days[-1] or (
        observed.date().isoformat() == days[-1] and observed.hour < 15
    ):
        raise ValueError("必须等完整持有窗口收盘并取得实际行情")
    if snapshot["mode"] == "prospective" and (
        snapshot["planned_execution"] != days[1] or parse_ts(snapshot["captured_at"]).date().isoformat() != day
    ):
        raise ValueError("冻结交易计划与实际核验日历不一致")

    result = {"schema_version": 1, "mode": snapshot["mode"], "trade_date": day, "first_fill_date": days[1],
              "valuation_date": days[-1], "settled_at": iso_ts(settled_at), "decision_sha256": snapshot["decision_sha256"],
              "outcome_sha256": digest(outcomes), "protocol": protocol, "arms": {}}
    if snapshot["status"] != "comparable":
        return {**result, "status": "incomplete", "reason": "三组冻结决策未全部就绪"}

    selected = {}
    size = 0 if snapshot["inputs"]["baseline"].get("risk_off") else plan.top_n
    for arm in ARMS:
        selected[arm] = snapshot["arms"][arm]["selected"]
        codes = selected[arm]
        if len(codes) != size or len(set(codes)) != len(codes) or not set(codes) <= plan.assignment.keys():
            raise ValueError("冻结持股名单与预登记不一致")
    codes = set().union(*selected.values())
    rows = outcomes["rows"]
    stocks = {code: _price_bars(rows.get(code, {}), days) for code in sorted(codes)}
    index = _price_bars(rows.get("000001", {}), days)
    missing = {code: [date for date in days if date not in bars]
               for code, bars in {**stocks, "000001": index}.items() if len(bars) != len(days)}
    if missing:
        return {**result, "status": "incomplete", "reason": "估值区间缺少行情", "missing_dates": missing}
    for code in stocks:
        for date in days:
            status = rows[code][date].get("tradestatus")
            if status not in ("0", "1"):
                return {**result, "status": "incomplete", "reason": f"{code} 在 {date} 的交易状态未知"}
            if status == "0":
                del stocks[code][date]
    if any(day not in bars for bars in stocks.values()):
        return {**result, "status": "incomplete", "reason": "候选股决策日停牌，缺少有效仓位定价"}
    cash = ASSESSMENT["initial_cash"]
    data = ReplayData(days, stocks, index, [], [])
    rules = StrategyRules(top_n=plan.top_n)
    for arm in ARMS:
        evaluated = run_weekly(data, days[1], rules, "market", cash, frozen_books={
            day: {"as_of": snapshot["captured_at"], "selected": selected[arm]},
        })
        evaluated["metrics"]["turnover"] = sum(
            row["price"] * row["quantity"] for row in evaluated["orders"] if row["status"] == "simulated_fill"
        ) / cash
        result["arms"][arm] = evaluated
    result["status"] = "complete"
    result["execution_parameters"] = {**execution_parameters(sorted(codes)),
                                      "decision_time": f"{CUTOFF_HOUR:02}:00", "valuation": "末日收盘估值"}
    return result
