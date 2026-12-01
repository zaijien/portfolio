"""模型价格与成本计算。

依据：https://api-docs.deepseek.com/quick_start/pricing/ （2026-11-17 核对）

三个关键事实，都会让「拍脑袋估成本」出错：

1. **分峰谷计费**。峰时是 UTC 周一至周五 01:00–04:00 与 06:00–10:00，
   峰时单价是谷时的 2 倍。同一个任务在凌晨跑和上午跑，成本差一倍。
2. **输入分 cache hit / cache miss**，命中价是未命中的约 1/50。
   多次分析同一批文档时，命中率对成本影响巨大。
3. 未配置单价的模型返回 None，报告里显示「未知」，不拿记忆里的数字充数。

保守起见，输入统一按 **cache miss** 计价（即成本上界）。宁可高估，
不低估——低估会让「预算守卫」失效。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

PEAK_HOURS_UTC: tuple[tuple[int, int], ...] = ((1, 4), (6, 10))


def is_peak(at: datetime | None = None) -> bool:
    """是否处于峰时计费区间。"""
    moment = (at or datetime.now(tz=timezone.utc)).astimezone(timezone.utc)
    if moment.weekday() >= 5:  # 周末全为谷时
        return False
    return any(start <= moment.hour < end for start, end in PEAK_HOURS_UTC)


@dataclass(frozen=True)
class ModelPrice:
    input_miss_peak: float
    input_miss_offpeak: float
    output_peak: float
    output_offpeak: float

    def cost_usd(self, prompt_tokens: int, completion_tokens: int, *, peak: bool) -> float:
        input_rate = self.input_miss_peak if peak else self.input_miss_offpeak
        output_rate = self.output_peak if peak else self.output_offpeak
        return (
            prompt_tokens / 1_000_000 * input_rate
            + completion_tokens / 1_000_000 * output_rate
        )


def price_for(pricing: dict[str, dict], model_id: str) -> ModelPrice | None:
    """缺配置或字段不全一律返回 None——「不知道」必须显式为 None。"""
    entry = pricing.get(model_id)
    if not entry:
        return None
    try:
        return ModelPrice(
            input_miss_peak=float(entry["input_miss_peak"]),
            input_miss_offpeak=float(entry["input_miss_offpeak"]),
            output_peak=float(entry["output_peak"]),
            output_offpeak=float(entry["output_offpeak"]),
        )
    except (KeyError, TypeError, ValueError):
        return None


def estimate_cost(
    pricing: dict[str, dict],
    model_id: str,
    prompt_tokens: int,
    completion_tokens: int,
    *,
    at: datetime | None = None,
) -> float | None:
    price = price_for(pricing, model_id)
    if price is None:
        return None
    return round(price.cost_usd(prompt_tokens, completion_tokens, peak=is_peak(at)), 8)
