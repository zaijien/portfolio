"""Isolated Backtrader comparison against one frozen LocalQuant strategy job."""

import argparse
import ast
from collections import Counter
from datetime import date, datetime, timedelta
from hashlib import sha256
import importlib.util
import json
from math import floor
from pathlib import Path

import backtrader as bt
import pandas as pd

from agents.strategy_research import save_report
from store.timeutil import TZ
from strategies.research_data import restore_inputs
from strategies.weekly_research import (
    Bar, FIRST_SIGNAL_LOOKBACK_DAYS, LOT, MARKET_GATE_MIN_RETURN, REBALANCE_CUTOFF, Signal,
    StrategyRules, _fill, run_weekly, signal_for, weekly_windows,
)


def feed(bars):
    frame = pd.DataFrame([{"day": day, "open": bar.open, "close": bar.close} for day, bar in sorted(bars.items())])
    frame.index = pd.to_datetime(frame.pop("day"))
    return bt.feeds.PandasData(dataname=frame, high=None, low=None, volume=None, openinterest=None)


class BrokerTrace:
    def notify_order(self, order):
        if order.status in (order.Submitted, order.Accepted):
            return
        self.orders.append({
            "decision": bt.num2date(order.created.dt).date().isoformat(),
            "date": bt.num2date(order.executed.dt or order.data.datetime[0]).date().isoformat(),
            "code": order.data._name,
            "side": "buy" if order.isbuy() else "sell", "requested": abs(order.created.size),
            "status": order.getstatusname(), "quantity": abs(order.executed.size),
            "price": order.executed.price, "fees": order.executed.comm,
        })


def run_native(strategy, bars, initial, **params):
    engine = bt.Cerebro(stdstats=False)
    engine.adddata(feed(bars), name="603386")
    engine.addstrategy(strategy, **params)
    engine.broker.setcash(initial)
    engine.broker.setcommission(commission=0.001)
    engine.addanalyzer(bt.analyzers.SharpeRatio, _name="sharpe", timeframe=bt.TimeFrame.Days, riskfreerate=0)
    result, = engine.run(runonce=False)
    return {"orders": result.orders, "last_value": engine.broker.getvalue(),
            "sharpe_daily": result.analyzers.sharpe.get_analysis()["sharperatio"]}


def qbot_sma_class(path):
    source = path.read_bytes()
    tree = ast.parse(source)
    strategy, = [node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "SmaCross"]
    namespace = {"bt": bt, "btind": bt.indicators}
    exec(compile(ast.Module(body=[strategy], type_ignores=[]), str(path), "exec"), namespace)

    class TracedSMA(BrokerTrace, namespace["SmaCross"]):
        def __init__(self):
            super().__init__()
            self.orders = []

    return TracedSMA, sha256(source).hexdigest()


class FrozenTargets(BrokerTrace, bt.Strategy):
    params = (("by_day", None),)

    def __init__(self):
        self.orders = []

    def next(self):
        day = self.datetime.date().isoformat()
        if day not in self.p.by_day:
            return
        change = self.p.by_day[day] - self.position.size
        if change > 0:
            self.buy(size=change)
        elif change < 0:
            self.sell(size=-change)


class WeeklyAdapter(bt.Strategy):
    params = (("tape", None), ("rules", None), ("start_date", None), ("capital", None),
              ("arm", "market"), ("positive_only", False))

    def __init__(self):
        self.tape = self.p.tape
        self.windows = weekly_windows(self.tape.days, self.p.start_date)
        self.cash = self.p.capital
        self.held = {}
        self.last_close = {}
        self.pending = {}
        self.cutoff = None
        self.orders, self.decisions, self.equity = [], [], []
        self.counts = {"announcement": 0, "sentiment": 0}

    def next(self):
        idx = len(self) - 1
        day = self.datetime.date().isoformat()
        assert day == self.tape.days[idx]
        targets = self.pending.pop(day, None)
        if targets is not None:
            changes = [(code, targets.get(code, 0) - self.held.get(code, 0))
                       for code in self.held.keys() | targets.keys()]
            for code, change in sorted(changes, key=lambda pair: (pair[1] > 0, pair[0])):
                if not change:
                    continue
                side = "buy" if change > 0 else "sell"
                order = _fill(day, code, side, abs(change), self.cash, self.tape.days[idx - 1], self.tape.stocks[code])
                self.orders.append(order)
                if order["status"] == "simulated_fill":
                    delta = order["quantity"] if change > 0 else -order["quantity"]
                    self.cash -= delta * order["price"] + order["fees"]
                    self.held[code] = self.held.get(code, 0) + delta
                    if not self.held[code]:
                        del self.held[code]
        for code, bars in self.tape.stocks.items():
            if day in bars:
                self.last_close[code] = bars[day].close
        equity = self.cash + sum(shares * self.last_close[code] for code, shares in self.held.items())
        if day >= self.p.start_date:
            self.equity.append({"date": day, "value": equity, "cash": self.cash})
        rules = self.p.rules
        if idx not in self.windows or idx < rules.lookback:
            return
        following = self.tape.days[self.windows[idx]]
        cutoff = datetime.combine(date.fromisoformat(day), REBALANCE_CUTOFF, TZ)
        since = self.cutoff or cutoff - timedelta(days=FIRST_SIGNAL_LOOKBACK_DAYS)
        self.cutoff = cutoff
        past = self.tape.days[idx - rules.lookback]
        market_return = self.tape.index[day].close / self.tape.index[past].close - 1
        inputs = {}
        if self.p.arm in ("announcement", "sentiment"):
            inputs["announcement"] = (signal_for(self.tape.announcements, cutoff, since, following), rules.announcement_weight)
        if self.p.arm in ("sentiment", "market_sentiment"):
            inputs["sentiment"] = (signal_for(self.tape.sentiment, cutoff, since, following), rules.sentiment_weight)
        scores, applied = {}, set()
        if not rules.use_market_gate or market_return >= MARKET_GATE_MIN_RETURN:
            for code, bars in self.tape.stocks.items():
                if past in bars and day in bars:
                    score = bars[day].close / bars[past].close - 1
                    for kind, (signals, weight) in inputs.items():
                        if code in signals:
                            signal = signals[code]
                            score += signal.score * weight
                            applied.add(signal.id)
                            self.counts[kind] += 1
                    scores[code] = score
        qualified = (code for code in scores if not self.p.positive_only or scores[code] > 0)
        selected = sorted(qualified, key=lambda code: (-scores[code], code))[:rules.top_n]
        targets = {code: floor(equity / rules.top_n / (self.last_close[code] * LOT)) * LOT for code in selected}
        self.pending[following] = targets
        self.decisions.append({"as_of": cutoff.isoformat(), "execution_date": following, "index_return": market_return,
                               "scores": scores, "targets": targets, "applied_signal_ids": sorted(applied)})


def compare(tape, start, rules, initial, *, arm="market", positive_only=True):
    engine = bt.Cerebro(stdstats=False)
    engine.adddata(feed(tape.index))
    engine.addstrategy(WeeklyAdapter, tape=tape, rules=rules, start_date=start, capital=initial,
                       arm=arm, positive_only=positive_only)
    adapter, = engine.run(runonce=False)
    baseline = run_weekly(tape, start, rules, arm, initial, positive_only=positive_only)
    equal = {"decisions": adapter.decisions == baseline["decisions"], "orders": adapter.orders == baseline["orders"],
             "equity": adapter.equity == baseline["equity"], "applied_signals": adapter.counts == baseline["applied_signal_counts"]}
    return {"equal": equal, "metrics": baseline["metrics"], "orders": adapter.orders,
            "decisions": adapter.decisions, "equity": adapter.equity}


def edge_checks():
    start = "2025-02-07"
    days = ["2025-02-07", "2025-02-10", "2025-02-11"]
    before = Bar(10, 10)
    return {
        "limit_up": _fill(days[1], "603386", "buy", 100, 10_000, start, {start: before, days[1]: Bar(11, 11)}),
        "limit_down": _fill(days[1], "603386", "sell", 100, 0, start, {start: before, days[1]: Bar(9, 9)}),
        "missing_open": _fill(days[1], "603386", "buy", 100, 10_000, start, {start: before}),
        "cash_cap": _fill(days[1], "603386", "buy", 100, 1000, start, {start: before, days[1]: before}),
    }


def synthetic_crossovers(strategy, capital):
    first = date(2025, 1, 1)
    prices = [100 - i for i in range(35)] + [65 + i for i in range(1, 36)] + [100 - i for i in range(1, 36)]
    bars = {(first + timedelta(days=i)).isoformat(): Bar(price, price) for i, price in enumerate(prices)}
    result = run_native(strategy, bars, capital)
    assert [order["side"] for order in result["orders"] if order["status"] == "Completed"] == ["buy", "sell"]
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("frozen_report", type=Path)
    parser.add_argument("qbot", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    raw = args.frozen_report.read_bytes()
    old = json.loads(raw)
    tape = restore_inputs(old["frozen_inputs"])
    if set(tape.stocks) != {"603386"} or set(tape.stocks["603386"]) != set(tape.days):
        parser.error("本探针只接受已知的 603386 完整冻结样本")
    start, capital = old["start"], old["initial_cash"]
    rules = StrategyRules.model_validate(old["plan"]["rules"])
    adapter = compare(tape, start, rules, capital)
    assert all(adapter["equal"].values())
    assert all(adapter[key] == old["arms"]["market"][key] for key in ("decisions", "orders", "equity"))
    stock = "603386"
    chart = tape.stocks[stock]
    # Date gate keeps recorded bars before the study available only as indicator warmup.
    strategy, fingerprint = qbot_sma_class(args.qbot / "qbot/strategies/sma_cross_strategy_bt.py")

    class DatedSMA(strategy):
        def next(self):
            if self.datetime.date().isoformat() >= start:
                super().next()

    sma = run_native(DatedSMA, chart, capital)
    assert sma["orders"] and all(order["date"] > order["decision"] for order in sma["orders"])
    raw_targets = {row["as_of"][:10]: row["targets"].get(stock, 0) for row in adapter["decisions"]}
    native = run_native(FrozenTargets, chart, capital, by_day=raw_targets)
    assert any(order["status"] == "Margin" for order in native["orders"])
    raw_limit = run_native(FrozenTargets, {"2025-02-07": Bar(10, 10), "2025-02-10": Bar(11, 11)},
                           capital, by_day={"2025-02-07": 100})
    assert raw_limit["orders"][0]["status"] == "Completed"
    sparse = run_native(FrozenTargets, {"2025-02-07": Bar(10, 10), "2025-02-11": Bar(10, 10)},
                        capital, by_day={"2025-02-07": 100})
    assert sparse["orders"][0]["date"] == "2025-02-11"
    edge = edge_checks()
    assert [order["reason"] for order in edge.values()] == [
        "limit_up", "limit_down", "missing_open_or_previous_close", "insufficient_cash"]
    signal_day = adapter["decisions"][0]["as_of"][:10]
    late = Signal("synthetic_late", stock, datetime.fromisoformat(f"{signal_day}T15:01:00+08:00"), 1, "synthetic")
    tape.sentiment.append(late)
    timing_rules = rules.model_copy(update={"use_market_gate": False})
    timing = compare(tape, start, timing_rules, capital, arm="market_sentiment")
    assert all(timing["equal"].values())
    assert late.id not in timing["decisions"][0]["applied_signal_ids"]
    assert late.id in timing["decisions"][1]["applied_signal_ids"]
    report = {"backtrader": bt.__version__, "input_sha256": sha256(raw).hexdigest(), "job_id": old["job_id"],
              "stock": stock, "period": [old["start"], old["end"]], "source_bars": len(chart),
              "qbot_source_sha256": fingerprint, "sma": sma, "synthetic_sma": synthetic_crossovers(strategy, capital),
              "weekly_adapter": adapter, "weekly_native_broker": native,
              "native_fills_at_limit_up": raw_limit["orders"], "local_execution_edges": edge,
              "native_sparse_feed": sparse["orders"],
              "signal_time_check": {"fixture": "synthetic", "ignored_at": timing["decisions"][0]["as_of"],
                                    "applied_at": timing["decisions"][1]["as_of"]},
              "qbot_files": {name: (args.qbot / name).is_file() for name in (
                  "qbot/gui/mainframe.py", "backend/pytrader/strategies/workflow_by_code.py", "requirements.txt")},
              "optional_dependencies": {name: importlib.util.find_spec(name) is not None
                                        for name in ("wx", "keras", "rlkit", "akshare", "tushare")}}
    save_report(args.output, report)
    print(json.dumps({"sma": dict(Counter(row["status"] for row in sma["orders"])),
                      "native_weekly": dict(Counter(row["status"] for row in native["orders"])),
                      "parity": adapter["equal"], "reference": adapter["metrics"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
