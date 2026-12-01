"""交易费用模型（按历史生效日期）。

费用规则必须按日期分段，不能用当前费率回算全部历史样本。

费率来源与假设：
  - 佣金：万 2.5，单笔最低 5 元。**视为已包含经手费与证管费**（券商佣金通常全包），
    因此不再单列交易规费，避免重复计费。这是假设，不是事实，报告里要写明。
  - 印花税：卖出单边。2023-08-28 起 0.05%，此前 0.1%。
  - 过户费：双向。2022-04-29 起沪深统一 0.001%；此前沪市 0.002%（深市不计），
    本模型对早期样本统一按 0.002% 计，属保守估计。
"""

from __future__ import annotations

from dataclasses import dataclass

COMMISSION_RATE = 0.00025
COMMISSION_MIN = 5.0

STAMP_DUTY_CUT_DATE = "2023-08-28"
STAMP_DUTY_AFTER = 0.0005
STAMP_DUTY_BEFORE = 0.001

TRANSFER_FEE_UNIFY_DATE = "2022-04-29"
TRANSFER_FEE_AFTER = 0.00001
TRANSFER_FEE_BEFORE = 0.00002

SLIPPAGE_SCENARIOS: dict[str, float] = {
    "low": 0.0005,
    "base": 0.0010,
    "high": 0.0020,
}


def stamp_duty_rate(day: str) -> float:
    return STAMP_DUTY_AFTER if day >= STAMP_DUTY_CUT_DATE else STAMP_DUTY_BEFORE


def transfer_fee_rate(day: str) -> float:
    return TRANSFER_FEE_AFTER if day >= TRANSFER_FEE_UNIFY_DATE else TRANSFER_FEE_BEFORE


def commission(amount: float) -> float:
    """佣金 = max(最低收费, 成交额 × 费率)。"""
    return max(COMMISSION_MIN, amount * COMMISSION_RATE)


@dataclass(frozen=True)
class TradeCosts:
    buy_commission: float
    buy_transfer: float
    sell_commission: float
    sell_transfer: float
    stamp_duty: float

    @property
    def total(self) -> float:
        return (
            self.buy_commission + self.buy_transfer
            + self.sell_commission + self.sell_transfer + self.stamp_duty
        )


def compute(
    *,
    entry_date: str,
    exit_date: str,
    buy_amount: float,
    sell_amount: float,
) -> TradeCosts:
    return TradeCosts(
        buy_commission=commission(buy_amount),
        buy_transfer=buy_amount * transfer_fee_rate(entry_date),
        sell_commission=commission(sell_amount),
        sell_transfer=sell_amount * transfer_fee_rate(exit_date),
        stamp_duty=sell_amount * stamp_duty_rate(exit_date),
    )


def apply_slippage(price: float, scenario: str, *, side: str) -> float:
    """滑点按方向不利施加：买入抬高，卖出压低。"""
    rate = SLIPPAGE_SCENARIOS[scenario]
    return price * (1 + rate) if side == "buy" else price * (1 - rate)
