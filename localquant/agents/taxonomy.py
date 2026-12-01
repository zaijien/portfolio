"""事件分类学 v0（草案）。

为什么必须有这张表：只抓「业绩预增」这类正向事件，会直接产生样本选择偏差
（V1.1 §6.3）。分类学必须同时包含正向、负向与中性事件，否则后续所有
「事件后收益」的统计都在一个有偏样本上做。

本版为草案，字段与粒度待阶段三数据探针用真实公告样本修订。
修订时必须同步提升 TAXONOMY_VERSION，并写入实验记录。
"""

from __future__ import annotations

from enum import Enum

TAXONOMY_VERSION = "v0.1-draft"


class Polarity(str, Enum):
    """事件对基本面的方向性含义，不是对股价的方向判断。"""

    POSITIVE = "positive"
    NEGATIVE = "negative"
    NEUTRAL = "neutral"
    UNKNOWN = "unknown"


class EventType(str, Enum):
    # 业绩
    EARNINGS_FORECAST = "earnings_forecast"
    EARNINGS_FLASH = "earnings_flash"
    PERIODIC_REPORT = "periodic_report"

    # 经营
    MAJOR_CONTRACT = "major_contract"

    # 股东与资本运作
    EQUITY_INCENTIVE = "equity_incentive"
    SHARE_BUYBACK = "share_buyback"
    SHAREHOLDER_CHANGE = "shareholder_change"
    REFINANCING = "refinancing"
    M_AND_A = "m_and_a"
    DIVIDEND = "dividend"

    # 风险
    LITIGATION = "litigation"
    REGULATORY_PENALTY = "regulatory_penalty"
    RISK_WARNING = "risk_warning"
    TRADING_HALT = "trading_halt"
    DELISTING_RISK = "delisting_risk"

    # 兜底
    OTHER = "other"


#: 方向性归类。注意 NEGATIVE 必须真实存在，不能只留正向类别。
POLARITY_MAP: dict[EventType, Polarity] = {
    EventType.EARNINGS_FORECAST: Polarity.UNKNOWN,   # 预增/预减皆可，需正文判定
    EventType.EARNINGS_FLASH: Polarity.UNKNOWN,
    EventType.PERIODIC_REPORT: Polarity.UNKNOWN,
    EventType.MAJOR_CONTRACT: Polarity.POSITIVE,
    EventType.EQUITY_INCENTIVE: Polarity.NEUTRAL,
    EventType.SHARE_BUYBACK: Polarity.POSITIVE,
    EventType.SHAREHOLDER_CHANGE: Polarity.UNKNOWN,  # 增持/减持皆可
    EventType.REFINANCING: Polarity.UNKNOWN,
    EventType.M_AND_A: Polarity.UNKNOWN,
    EventType.DIVIDEND: Polarity.POSITIVE,
    EventType.LITIGATION: Polarity.NEGATIVE,
    EventType.REGULATORY_PENALTY: Polarity.NEGATIVE,
    EventType.RISK_WARNING: Polarity.NEGATIVE,
    EventType.TRADING_HALT: Polarity.UNKNOWN,
    EventType.DELISTING_RISK: Polarity.NEGATIVE,
    EventType.OTHER: Polarity.UNKNOWN,
}

#: LLM 输出的 event_type 必须落在此集合内（§8.2 强制）
ALLOWED_EVENT_TYPES: frozenset[str] = frozenset(t.value for t in EventType)


def polarity_of(event_type: str) -> Polarity:
    try:
        return POLARITY_MAP[EventType(event_type)]
    except ValueError:
        return Polarity.UNKNOWN
