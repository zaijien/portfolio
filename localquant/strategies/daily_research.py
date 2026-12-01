"""Shared signal observation and next-session execution for daily strategies."""

from itertools import groupby
from math import floor

from strategies.weekly_research import LOT, _fill, execution_parameters


def daily_execution(code: str, signal_schedule: str) -> dict:
    return {**execution_parameters([code]), "schedule": signal_schedule,
            "execution": "下一交易日开盘尝试执行一次，受阻的订单失效",
            "position_sizing": "买入按当时可动用现金和决策收盘价估算，向下取整手；卖出按全部持股"}


def observe_signals(days, bars, start, warmup: int, configure):
    import backtrader as bt
    import pandas as pd

    class Observer(bt.Strategy):
        def __init__(self):
            self.read = configure(bt, self.data.close)
            self.signals = {}
            self.observed = 0

        def next(self):
            day = self.data.datetime.date().isoformat()
            if day < start:
                return
            self.observed += 1
            if signal := self.read():
                self.signals[day] = signal

    signals, observed = {}, 0
    # Missing observations break the indicator window instead of compressing trading time.
    for present, dates in groupby(days, key=bars.__contains__):
        segment = list(dates)
        if not present or len(segment) < warmup or segment[-1] < start:
            continue
        frame = pd.DataFrame({"open": [bars[d].open for d in segment], "close": [bars[d].close for d in segment]},
                             index=pd.to_datetime(segment))
        engine = bt.Cerebro(stdstats=False)
        engine.adddata(bt.feeds.PandasData(dataname=frame, high=None, low=None, volume=None, openinterest=None))
        engine.addstrategy(Observer)
        result, = engine.run(runonce=False)
        signals.update(result.signals)
        observed += result.observed
    return signals, observed, bt.__version__


def run_daily(data, start: str, cash_fraction: float, initial: float, signals: dict,
              observed: int, *, buy_signal: str, warmup_reason: str) -> dict:
    if observed == 0:
        return {"status": "blocked", "reason": warmup_reason}
    code, = data.stocks
    bars = data.stocks[code]
    cash, shares, last_close, peak, drawdown = initial, 0, None, initial, 0.0
    decisions, orders, equity = [], [], []
    pending = None
    for index, day in enumerate(data.days):
        if pending:
            side, requested = pending
            order = _fill(day, code, side, requested, cash, data.days[index - 1], bars)
            orders.append(order)
            if order["status"] == "simulated_fill":
                change = order["quantity"] if side == "buy" else -order["quantity"]
                shares += change
                cash -= change * order["price"] + order["fees"]
            pending = None
        if day in bars:
            last_close = bars[day].close
        value = cash + (shares * last_close if shares else 0)
        if day >= start:
            peak = max(peak, value)
            drawdown = max(drawdown, 1 - value / peak)
            equity.append({"date": day, "cash": cash, "value": value, "shares": shares,
                           "stale_mark": bool(shares and day not in bars)})
        if day not in signals:
            continue
        signal = signals[day]
        following = data.days[index + 1] if index + 1 < len(data.days) else None
        side = "buy" if signal["signal"] == buy_signal else "sell"
        quantity = floor(cash * cash_fraction / (bars[day].close * LOT)) * LOT if side == "buy" else shares
        reason = "submitted"
        if (side == "buy" and shares) or (side == "sell" and not shares):
            reason = "position"
        elif quantity == 0:
            reason = "size_below_lot"
        elif following is None:
            reason = "end_of_period"
        else:
            pending = (side, quantity)
        decisions.append({**signal, "as_of": f"{day}T15:00:00+08:00", "execution_date": following,
                          "holdings": shares, "action": reason})
    fills = [order for order in orders if order["status"] == "simulated_fill"]
    return {"status": "complete", "decisions": decisions, "orders": orders, "equity": equity,
            "observed_sessions": observed, "metrics": {
                "net_return": equity[-1]["value"] / initial - 1, "max_drawdown": drawdown,
                "fees": sum(order["fees"] for order in fills), "simulated_fills": len(fills),
                "blocked_orders": len(orders) - len(fills), "decisions": len(decisions),
            }}
