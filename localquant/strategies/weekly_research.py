"""Deterministic weekly portfolio replay for the strategy research agent."""

from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from math import floor
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from quant import costs, rules_trading
from store.timeutil import MARKET_CLOSE, TZ, cutoff_on

Arm = Literal["market", "announcement", "sentiment", "market_sentiment"]
Comparison = Literal["standard", "sentiment_only", "market_only", "announcement_only", "all_signals"]
ARMS: tuple[Arm, ...] = ("market", "announcement", "sentiment")
COMPARISON_ARMS: dict[Comparison, tuple[Arm, ...]] = {
    "standard": ARMS,
    "market_only": ("market",),
    "announcement_only": ("market", "announcement"),
    "sentiment_only": ("market", "market_sentiment"),
    "all_signals": ("market", "announcement", "market_sentiment", "sentiment"),
}
ANNOUNCEMENT_MODES = {"standard", "announcement_only", "all_signals"}
LOT = 100
REBALANCE_CUTOFF = MARKET_CLOSE
REPLAY_PUBLICATION_POLICY = "verified_minute_only"
SLIPPAGE_SCENARIO = "base"
MARKET_GATE_MIN_RETURN = 0.0
FIRST_SIGNAL_LOOKBACK_DAYS = 7


def execution_parameters(codes: list[str], *, positive_only: bool = False) -> dict:
    """Snapshot the fixed settings and fee schedule used by the simulator."""
    return {
        "timezone": TZ.key,
        "decision_time": REBALANCE_CUTOFF.isoformat(timespec="minutes"),
        "schedule": "每周最后一个交易日",
        "execution": "下一交易日开盘，先卖后买，按股票代码依次处理",
        "position_sizing": "组合净值按目标持股数等分，按决策收盘价向下取整手",
        "lot_size": LOT,
        "market_gate_min_return": MARKET_GATE_MIN_RETURN,
        "first_signal_lookback_days": FIRST_SIGNAL_LOOKBACK_DAYS,
        "positive_score_required": positive_only,
        "slippage": {"scenario": SLIPPAGE_SCENARIO, "rate": costs.SLIPPAGE_SCENARIOS[SLIPPAGE_SCENARIO]},
        "price_limits": {code: rules_trading.limit_pct(code) for code in codes},
        "price_limit_rule": "有当日参考价和风险警示证据时用于撮合。沪市主板风险警示股 2026-07-06 前为 5%，此后为 10%。",
        "commission": {"rate": costs.COMMISSION_RATE, "min_cny": costs.COMMISSION_MIN},
        "transfer_fee": {"effective_from": costs.TRANSFER_FEE_UNIFY_DATE,
                         "before": costs.TRANSFER_FEE_BEFORE, "after": costs.TRANSFER_FEE_AFTER},
        "stamp_duty": {"effective_from": costs.STAMP_DUTY_CUT_DATE,
                       "before": costs.STAMP_DUTY_BEFORE, "after": costs.STAMP_DUTY_AFTER},
    }


class StrategyRules(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    lookback: Literal[5, 10, 20] = 20
    top_n: int = Field(default=2, ge=1, le=5)
    use_market_gate: bool = True
    announcement_weight: float = Field(default=0.03, gt=0, le=0.05)
    sentiment_weight: float = Field(default=0.02, gt=0, le=0.05)


@dataclass(frozen=True)
class Signal:
    id: str
    code: str
    available_at: datetime
    score: float
    source: str
    valid_through: str | None = None
    valid_from: str | None = None

    def as_record(self) -> dict:
        return {**asdict(self), "available_at": self.available_at.isoformat()}


@dataclass(frozen=True)
class Bar:
    open: float
    close: float
    reference_close: float | None = None
    risk_warning: bool | None = None


@dataclass(frozen=True)
class ReplayData:
    days: list[str]
    stocks: dict[str, dict[str, Bar]]
    index: dict[str, Bar]
    announcements: list[Signal]
    sentiment: list[Signal]


def weekly_windows(days: list[str], start: str) -> dict[int, int]:
    windows = {}
    for idx, day in enumerate(days[:-1]):
        week = date.fromisoformat(day).isocalendar()[:2]
        if day >= start and week != date.fromisoformat(days[idx + 1]).isocalendar()[:2]:
            windows[idx] = idx + 1
    return windows


def signal_for(records: list[Signal], cutoff: datetime, previous: datetime,
               execution_day: str) -> dict[str, Signal]:
    eligible = sorted(
        (item for item in records if previous < item.available_at <= cutoff
         and (item.valid_from is None or item.valid_from <= execution_day)
         and (item.valid_through is None or execution_day <= item.valid_through)),
        key=lambda item: (item.available_at, item.id),
    )
    return {item.code: item for item in eligible}


def _fill(day: str, code: str, side: str, quantity: int, cash: float,
          previous_day: str | None, bars: dict[str, Bar], *, quantity_step: int = LOT,
          minimum_buy: int = LOT, price_limit: float | None = None) -> dict:
    bar = bars.get(day)
    previous = bars.get(previous_day) if previous_day is not None else None
    order = {"date": day, "code": code, "side": side, "requested": quantity}
    if bar is None or (bar.reference_close is None and previous is None):
        return {**order, "status": "blocked", "reason": "missing_open_or_previous_close"}
    reference = bar.reference_close if bar.reference_close is not None else previous.close
    pct = price_limit if price_limit is not None else rules_trading.limit_pct(
        code, "ST" if bar.risk_warning else None, trade_date=day)
    if bar.reference_close is not None or bar.risk_warning is not None:
        order.update(reference_close=reference, risk_warning=bar.risk_warning, limit_pct=pct)
    check_price = rules_trading.cannot_buy_at if side == "buy" else rules_trading.cannot_sell_at
    blocked, reason = check_price(bar.open, reference, pct)
    if blocked:
        return {**order, "status": "blocked", "reason": reason}
    price = costs.apply_slippage(bar.open, SLIPPAGE_SCENARIO, side=side)
    if side == "buy":
        price = min(price, rules_trading.limit_up_price(reference, pct))
        quantity = min(quantity, max(0, floor((cash - costs.COMMISSION_MIN) / (price * quantity_step)) * quantity_step))
    else:
        price = max(price, rules_trading.limit_down_price(reference, pct))

    def fee(amount: float) -> float:
        rate = costs.transfer_fee_rate(day) + (costs.stamp_duty_rate(day) if side == "sell" else 0)
        return costs.commission(amount) + amount * rate

    if side == "buy":
        while quantity >= minimum_buy and quantity * price + fee(quantity * price) > cash:
            quantity -= quantity_step
        if quantity < minimum_buy:
            quantity = 0
    if not quantity:
        return {**order, "status": "blocked", "reason": "insufficient_cash"}
    return {**order, "status": "simulated_fill", "quantity": quantity, "price": price,
            "fees": fee(quantity * price)}


def run_weekly(data: ReplayData, start: str, rules: StrategyRules, arm: Arm,
               initial_cash: float, *, positive_only: bool = False,
               frozen_books: dict[str, dict] | None = None) -> dict:
    """Rank at the weekly close and submit orders for the next session's open."""
    days = data.days
    windows = weekly_windows(days, start)
    cash = initial_cash
    held: dict[str, int] = {}
    closes: dict[str, float] = {}
    targets: dict[str, int] = {}
    next_orders = None
    previous_cutoff = None
    orders, equity, decisions = [], [], []
    applied_counts = {"announcement": 0, "sentiment": 0}
    for idx, day in enumerate(days):
        if idx == next_orders:
            for side in ("sell", "buy"):
                for code in sorted(held.keys() | targets.keys()):
                    difference = targets.get(code, 0) - held.get(code, 0)
                    quantity = -difference if side == "sell" else difference
                    if quantity <= 0:
                        continue
                    order = _fill(day, code, side, quantity, cash, days[idx - 1], data.stocks[code])
                    orders.append(order)
                    if order["status"] == "simulated_fill":
                        signed = order["quantity"] if side == "buy" else -order["quantity"]
                        cash -= signed * order["price"] + order["fees"]
                        held[code] = held.get(code, 0) + signed
                        if not held[code]:
                            del held[code]
        closes.update({code: bars[day].close for code, bars in data.stocks.items() if day in bars})
        value = cash + sum(quantity * closes[code] for code, quantity in held.items())
        if day >= start:
            valuation = {"date": day, "value": value, "cash": cash}
            stale_codes = sorted(code for code in held if day not in data.stocks[code])
            if frozen_books is not None:
                valuation["positions"] = held.copy()
            if frozen_books is not None or stale_codes:
                valuation["stale_codes"] = stale_codes
            equity.append(valuation)
        if frozen_books is not None:
            book = frozen_books.get(day)
            if book and idx + 1 < len(days):
                targets = {
                    code: floor(value / rules.top_n / (closes[code] * LOT)) * LOT
                    for code in book["selected"]
                }
                next_orders = idx + 1
                decisions.append({"as_of": book["as_of"], "execution_date": days[next_orders],
                                  "targets": targets, "selected": book["selected"]})
            continue
        if idx not in windows or idx < rules.lookback:
            continue
        cutoff = cutoff_on(day, REBALANCE_CUTOFF)
        since = previous_cutoff or cutoff - timedelta(days=FIRST_SIGNAL_LOOKBACK_DAYS)
        previous_cutoff = cutoff
        older = days[idx - rules.lookback]
        index_return = data.index[day].close / data.index[older].close - 1
        execution_day = days[windows[idx]]
        market_allows_ranking = not rules.use_market_gate or index_return >= MARKET_GATE_MIN_RETURN
        missing_rank_codes = sorted(code for code, bars in data.stocks.items()
                                    if day not in bars or older not in bars) if market_allows_ranking else []
        missing_held_codes = sorted(set(held) & set(missing_rank_codes))
        if market_allows_ranking and missing_held_codes:
            decisions.append({"as_of": cutoff.isoformat(), "execution_date": execution_day,
                              "index_return": index_return, "scores": {}, "targets": held.copy(),
                              "applied_signal_ids": [], "status": "skipped",
                              "missing_held_codes": missing_held_codes, "missing_rank_codes": missing_rank_codes})
            continue
        news = signal_for(data.announcements, cutoff, since, execution_day) if arm in ("announcement", "sentiment") else {}
        mood = signal_for(data.sentiment, cutoff, since, execution_day) if arm in ("sentiment", "market_sentiment") else {}
        scores, applied = {}, set()
        if market_allows_ranking:
            for code, bars in data.stocks.items():
                if older not in bars or day not in bars:
                    continue
                score = bars[day].close / bars[older].close - 1
                for kind, signals, weight in (
                    ("announcement", news, rules.announcement_weight),
                    ("sentiment", mood, rules.sentiment_weight),
                ):
                    if signal := signals.get(code):
                        score += weight * signal.score
                        applied.add(signal.id)
                        applied_counts[kind] += 1
                scores[code] = score
        eligible_codes = [code for code, score in scores.items() if not positive_only or score > 0]
        selected = sorted(eligible_codes, key=lambda code: (-scores[code], code))[:rules.top_n]
        targets = {
            code: floor(value / rules.top_n / (closes[code] * LOT)) * LOT
            for code in selected
        }
        next_orders = windows[idx]
        decisions.append({"as_of": cutoff.isoformat(), "execution_date": execution_day,
                          "index_return": index_return, "scores": scores,
                          "targets": targets, "applied_signal_ids": sorted(applied)})
        if missing_rank_codes:
            decisions[-1]["missing_rank_codes"] = missing_rank_codes
    peak = initial_cash
    max_drawdown = 0.0
    for row in equity:
        peak = max(peak, row["value"])
        max_drawdown = max(max_drawdown, 1 - row["value"] / peak)
    fills = [order for order in orders if order["status"] == "simulated_fill"]
    return {
        "metrics": {"net_return": equity[-1]["value"] / initial_cash - 1,
                    "max_drawdown": max_drawdown, "simulated_fills": len(fills),
                    "blocked_orders": len(orders) - len(fills),
                    "fees": sum(order["fees"] for order in fills),
                    "decisions": len(decisions)},
        "equity": equity, "orders": orders, "decisions": decisions,
        "applied_signal_counts": applied_counts,
    }
