"""Execution rules that require evidence specific to an opening or settlement."""

from math import floor

from quant import costs
from strategies.weekly_research import SLIPPAGE_SCENARIO


def fill_unbounded(session: str, side: str, quantity: int, cash: float, opening) -> dict:
    """Use the reported opening price and modeled fees for a verified no-limit session."""
    price = costs.apply_slippage(opening.open_price, SLIPPAGE_SCENARIO, side=side)
    rate = costs.transfer_fee_rate(session) + (costs.stamp_duty_rate(session) if side == "sell" else 0)

    def fees(amount: float) -> float:
        return costs.commission(amount) + amount * rate

    if side == "buy":
        fee_per_step = price * opening.step
        by_minimum = (cash - costs.COMMISSION_MIN) / (fee_per_step * (1 + rate))
        by_percentage = cash / (fee_per_step * (1 + rate + costs.COMMISSION_RATE))
        quantity = min(quantity, max(0, floor(min(by_minimum, by_percentage))) * opening.step)
        while quantity >= opening.min_buy and quantity * price + fees(quantity * price) > cash:
            quantity -= opening.step
        if quantity < opening.min_buy:
            return {"status": "blocked", "reason": "insufficient_cash"}
    return {"status": "simulated_fill", "quantity": quantity, "price": price, "fees": fees(quantity * price)}


def post_security_conversion(data, portfolio, origin: str, session: str, closing_quotes: dict,
                             entitlement_actions: list, cutoff) -> tuple[dict | None, str | None]:
    """Deliver confirmed integral shares at close; preserve old holdings if required evidence is absent."""
    conversion = data.conversions.get(origin)
    if (conversion is None or conversion.effective > session or not conversion.evidence.visible(session, cutoff)
            or not data.securities[origin].delisted(session, cutoff)):
        return None, None
    target = conversion.target_security
    security = data.securities[target]
    if (security.list_date > session or not security.identity.visible(session, cutoff)
            or security.trading_ended(session, cutoff) or target not in closing_quotes):
        return None, "conversion_target_valuation_unverified"
    if portfolio.pending_shares(origin) or any(action.code == target for action in entitlement_actions):
        return None, "conversion_entitlement_order_unverified"
    quantity = portfolio.positions[origin]
    delivered = quantity * conversion.shares_per_share
    if delivered != delivered.to_integral_value():
        return None, "conversion_fraction_unverified"
    portfolio.positions[origin] = 0
    portfolio.positions[target] = portfolio.positions.get(target, 0) + int(delivered)
    return {"date": session, "security": origin, "shares": quantity, "type": "security_conversion",
            "target_security": target, "target_shares": int(delivered),
            "evidence": conversion.evidence.source_sha256}, None
