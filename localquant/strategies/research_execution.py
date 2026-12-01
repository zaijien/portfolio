"""Versioned, conservative opening execution for the Shanghai research pilot."""

from dataclasses import asdict, dataclass, field

from quant import rules_trading
from strategies.action_ledger import Portfolio
from strategies.dividend_tax import POLICY, SUPPORTED_FROM
from strategies.weekly_research import _fill

RULES_VERSION = "sse-opening-v1"
OLD = "https://www.sse.com.cn/lawandrules/sselawsrules2025/repeal/rules/c/c_20250612_10824490.shtml"
NEW = "https://www.sse.com.cn/lawandrules/sselawsrules2025/stocks/exchange/c/c_20260424_10816482.shtml"
RULE_BOUNDARY = "2026-07-06"


@dataclass(frozen=True)
class ExecutionRule:
    board: str
    source_url: str
    min_quantity: int
    quantity_step: int
    max_quantity: int
    version: str = RULES_VERSION

    def target(self, shares: int) -> int:
        quantity = shares // self.quantity_step * self.quantity_step
        return quantity if quantity >= self.min_quantity else 0


def rule_on(code: str, day: str) -> ExecutionRule | None:
    board = rules_trading.board_of(code)
    if day < "2025-01-01" or board not in ("sse_main", "star"):
        return None
    source_url = NEW if day >= RULE_BOUNDARY else OLD
    return (ExecutionRule(board, source_url, 200, 1, 100_000) if board == "star"
            else ExecutionRule(board, source_url, 100, 100, 1_000_000))


@dataclass
class OpeningOrders:
    day: str
    bought: dict[str, int] = field(default_factory=dict)

    def execute(self, portfolio: Portfolio, code: str, side: str, quantity: int,
                previous: str | None, bars: dict, *, ex_date: bool = False,
                cash_limit: float | None = None, suspended: bool = False,
                retirement=None) -> dict:
        held = portfolio.positions.get(code, 0)
        sellable = held - self.bought.get(code, 0)
        rule = rule_on(code, self.day)
        bar = bars.get(self.day)
        prior = bars.get(previous)
        reference = (bar.reference_close if bar and bar.reference_close is not None
                     else prior.close if prior and not ex_date else None)
        order = {"date": self.day, "code": code, "side": side, "requested": quantity,
                 "sellable_before": sellable, "rule": asdict(rule) if rule else None, "reference_close": reference}
        reason = None
        retirement_reason, price_limit = retirement.order_rule(code, self.day, side) if retirement else (None, None)
        if retirement_reason:
            reason = retirement_reason
        elif portfolio.tax_policy == POLICY and self.day < SUPPORTED_FROM:
            reason = "tax_rules_uncovered"
        elif rule is None:
            reason = "unknown_execution_rule"
        elif bar is None:
            reason = "confirmed_suspension" if suspended else "missing_open"
        elif reference is None:
            reason = "missing_reference_close"
        elif price_limit is None and rule.board == "sse_main" and self.day < RULE_BOUNDARY and bar.risk_warning is None:
            reason = "unknown_historical_risk_warning"
        elif side == "sell" and quantity > sellable:
            reason = "insufficient_sellable_t_plus_one"
        elif portfolio.tax_policy == POLICY and side == "sell" and sum(
            lot.quantity for lot in portfolio.dividend_tax.lots.get(code, [])
        ) != held:
            reason = "tax_lot_mismatch"
        if reason:
            return {**order, "status": "blocked", "reason": reason}
        limit = price_limit if price_limit is not None else rules_trading.limit_pct(
            code, "ST" if bar.risk_warning else None, trade_date=self.day)
        order.update(limit_pct=limit, risk_warning=bar.risk_warning,
                     limit_up=rules_trading.limit_up_price(reference, limit),
                     limit_down=rules_trading.limit_down_price(reference, limit))
        allowed = min(quantity, rule.max_quantity)
        if side != "sell" or allowed != held:
            allowed = rule.target(allowed)
        if allowed <= 0:
            return {**order, "status": "blocked", "reason": "below_minimum_order"}
        cash = portfolio.cash if cash_limit is None else min(portfolio.cash, cash_limit)
        fill = _fill(self.day, code, side, allowed, cash, previous, bars,
                     quantity_step=rule.quantity_step, minimum_buy=rule.min_quantity, price_limit=price_limit)
        if fill["status"] == "simulated_fill":
            shares = fill["quantity"]
            signed = shares if side == "buy" else -shares
            portfolio.credit(-signed * fill["price"] - fill["fees"])
            portfolio.positions[code] = held + signed
            if side == "buy":
                portfolio.register_buy(code, self.day, shares)
                self.bought[code] = self.bought.get(code, 0) + shares
            else:
                tax = portfolio.register_sale(code, self.day, shares)
                if tax:
                    fill["dividend_tax"] = tax
        return {**fill, **order}
