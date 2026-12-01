"""A 股撮合规则：涨跌幅限制、涨跌停价、成交可行性判断。

规则必须按板块与状态区分，不能写死 10%：
  主板（60/00）10%；创业板（30）与科创板（68）20%。
沪市主板 ST 旧规则为 5%，自 2026-07-06 起为 10%。

已知简化（必须在报告里写明）：
  - ST 状态用「当前名称是否含 ST」近似，没有历史 ST 区间表（instrument_status 已建但未填）；
  - 新股上市初期无涨跌幅限制的规则未处理（样本中无新股）。
这两项都可能让个别日的涨跌停价算错，属于已知误差。
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal


def board_of(code: str) -> str:
    if code.startswith("60"):
        return "sse_main"
    if code.startswith("00"):
        return "szse_main"
    if code.startswith("30"):
        return "chinext"
    if code.startswith("68"):
        return "star"
    return "unknown"


def is_st(name: str | None) -> bool:
    return bool(name) and ("ST" in name.upper())


def limit_pct(code: str, name: str | None = None, *, trade_date: str | None = None) -> float:
    board = board_of(code)
    if board == "sse_main" and trade_date is not None and trade_date >= "2026-07-06":
        return 0.10
    if board in ("sse_main", "szse_main") and is_st(name):
        return 0.05
    if board in ("sse_main", "szse_main"):
        return 0.10
    if board in ("chinext", "star"):
        return 0.20
    # 未知板块按最宽限制处理并上报，不猜
    return 0.20


def round_price(value: float) -> float:
    """交易所价格保留两位小数，四舍五入（不用银行家舍入）。"""
    return float(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def limit_up_price(prev_close: float, pct: float) -> float:
    return round_price(prev_close * (1 + pct))


def limit_down_price(prev_close: float, pct: float) -> float:
    return round_price(prev_close * (1 - pct))


def cannot_buy_at(price: float, prev_close: float, pct: float) -> tuple[bool, str | None]:
    """给定成交价与昨收，判断是否因涨停而买不到。

    只有一种情况视为「买不到」：成交价已经等于涨停价。
    盘中打开涨停的情况日线无法还原，按不可知处理（见报告「实际成交可验证率」一节）。
    """
    if price >= limit_up_price(prev_close, pct) - 1e-9:
        return True, "limit_up"
    return False, None


def cannot_sell_at(price: float, prev_close: float, pct: float) -> tuple[bool, str | None]:
    if price <= limit_down_price(prev_close, pct) + 1e-9:
        return True, "limit_down"
    return False, None
