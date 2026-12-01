"""Cash and return attribution from the same frozen weekly price tape."""

from math import floor, fsum

from strategies.weekly_research import LOT, ReplayData, _fill

VERSION = 2


def split_return(orders: list[dict], net_return: float, initial_cash: float, stocks: dict) -> dict:
    fills = [order for order in orders if order["status"] == "simulated_fill"]
    fees = fsum(order["fees"] for order in fills)
    slippage = fsum(
        (order["price"] - stocks[order["code"]][order["date"]].open)
        * order["quantity"] * (1 if order["side"] == "buy" else -1)
        for order in fills
    )
    return {
        "net_return": net_return,
        "gross_return": net_return + (fees + slippage) / initial_cash,
        "fees_cny": fees,
        "slippage_cny": slippage,
    }


def buy_and_hold(data: ReplayData, sessions: list[str], initial_cash: float, *, version: int = VERSION) -> dict:
    first, last = sessions[0], sessions[-1]
    previous = data.days[data.days.index(first) - 1] if first != data.days[0] else None
    required = (first, last) if version == 1 else (previous, first, last)
    missing = {code: [day for day in dict.fromkeys(required) if day not in bars]
               for code, bars in sorted(data.stocks.items())}
    missing = {code: dates for code, dates in missing.items() if dates}
    if missing:
        return {"status": "unavailable", "missing_quotes": missing}
    budget = initial_cash / len(data.stocks)
    orders, end_values = [], []
    for code, bars in sorted(data.stocks.items()):
        sizing_price = bars[first].open if version == 1 else bars[previous].close
        quantity = floor(budget / (sizing_price * LOT)) * LOT
        if quantity == 0:
            order = {"date": first, "code": code, "side": "buy", "status": "blocked",
                     "requested": 0, "reason": "insufficient_cash"}
        else:
            order = _fill(first, code, "buy", quantity, budget, previous, bars)
        if version == VERSION:
            order["sizing_price"] = sizing_price
        orders.append(order)
        if order["status"] == "simulated_fill":
            end_values.append(budget + order["quantity"] * (bars[last].close - order["price"]) - order["fees"])
        else:
            end_values.append(budget)
    return {"status": "complete", "orders": orders, "filled_stocks": sum(
        order["status"] == "simulated_fill" for order in orders
    ), **split_return(orders, fsum(end_values) / initial_cash - 1, initial_cash, data.stocks)}


def performance_attribution(data: ReplayData, start: str, initial_cash: float, arms: dict,
                            *, version: int = VERSION) -> dict:
    if version not in (1, VERSION):
        raise ValueError("未知的收益归因版本")
    sessions = [day for day in data.days if day >= start]
    first, last = sessions[0], sessions[-1]
    benchmark = buy_and_hold(data, sessions, initial_cash, version=version)
    index = ({"status": "complete", "price_return": data.index[last].close / data.index[first].open - 1}
             if first in data.index and last in data.index else {"status": "unavailable"})
    accounts = {}
    for name, arm in arms.items():
        if arm["status"] != "complete":
            continue
        result = split_return(arm["orders"], arm["metrics"]["net_return"], initial_cash, data.stocks)
        if benchmark["status"] == "complete" and benchmark["filled_stocks"]:
            result["excess_vs_pool"] = result["net_return"] - benchmark["net_return"]
        if index["status"] == "complete":
            result["excess_vs_index_price"] = result["net_return"] - index["price_return"]
        accounts[name] = result
    return {"version": version, "first_session": first, "last_session": last, "buy_and_hold": benchmark,
            "index": index, "arms": accounts, "corporate_actions_included": False}
