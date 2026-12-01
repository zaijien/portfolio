"""数据源适配器的公共契约。

统一返回 AnnouncementRecord，使上层不感知具体供应商（V1.1 §6.2）。

核心区分（DATA-PROBE-001 发现后确立，见 migration 003）：
    publish_date —— 发布日期，永远已知，required
    publish_time —— 精确时刻，可能未知，None 表示「不知道」

数据源常把「只有日期」存成 00:00:00。若直接当成时刻使用，等于把不知道
伪装成知道——这正是本项目最要防的错误。适配器的职责就是在入口处识别并降级。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from store import rules
from store.timeutil import TZ, iso_ts


class SourceError(RuntimeError):
    """适配器内部错误（解析失败等），与网络层错误区分开。"""


@dataclass
class AnnouncementRecord:
    source: str
    stock_code: str
    stock_name: str | None
    title: str
    source_ann_id: str
    source_url: str
    pdf_url: str | None
    publish_date: str                   # YYYY-MM-DD，永远已知
    publish_time_raw: str
    publish_time: str | None            # ISO 8601 +08:00 或 None
    publish_time_precision: str         # minute | day | unknown
    timestamp_confidence: float
    size_kb: float | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not rules.is_valid_date(self.publish_date):
            raise SourceError(f"publish_date 未规范化: {self.publish_date!r}")
        if self.publish_time is not None:
            if not rules.is_valid_iso_ts(self.publish_time):
                raise SourceError(f"publish_time 未规范化: {self.publish_time!r}")
            if self.publish_time[:10] != self.publish_date:
                raise SourceError(
                    f"publish_time 与 publish_date 不同天: {self.publish_time} vs {self.publish_date}"
                )
        rules.check(self.publish_time_precision, self.timestamp_confidence, self.publish_time)

    @property
    def has_clock_time(self) -> bool:
        return self.publish_time is not None


def epoch_ms_to_shanghai(value: int | float) -> datetime:
    """毫秒时间戳 → Asia/Shanghai 的 datetime。"""
    return datetime.fromtimestamp(value / 1000.0, tz=TZ)


def epoch_ms_to_iso(value: int | float) -> str:
    return iso_ts(epoch_ms_to_shanghai(value))


def is_midnight(dt: datetime) -> bool:
    """时分秒全为 0。

    数据源普遍用 00:00:00 表示「只有日期」。必须把它识别为「无时刻」，
    而不是当成「凌晨 0 点发布」。
    """
    return dt.hour == 0 and dt.minute == 0 and dt.second == 0


def parse_cn_time(text: str) -> datetime | None:
    """解析 'YYYY-MM-DD HH:MM:SS' 形式（无时区），按 Asia/Shanghai 解释。"""
    text = (text or "").strip()
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})(?:[ T](\d{2}):(\d{2})(?::(\d{2}))?)?", text)
    if not m:
        return None
    try:
        return datetime(
            int(m.group(1)), int(m.group(2)), int(m.group(3)),
            int(m.group(4) or 0), int(m.group(5) or 0), int(m.group(6) or 0),
            tzinfo=TZ,
        )
    except ValueError:
        return None


def normalize_title(text: str) -> str:
    """归一化标题用于跨源匹配：去股票简称前缀、去标点空白、全角转半角。"""
    text = unicodedata.normalize("NFKC", text or "")
    if ":" in text[:20] or "：" in text[:20]:
        for sep in (":", "："):
            head, _, tail = text.partition(sep)
            if head and len(head) <= 12:
                text = tail
                break
    text = re.sub(r"[\s\u3000·・,，。.、;；:：()（）\[\]【】\"'“”‘’/\\_-]+", "", text)
    return text


def title_similarity(a: str, b: str) -> float:
    """基于字符集合的 Jaccard 相似度，够用且不依赖分词。"""
    na, nb = normalize_title(a), normalize_title(b)
    if not na or not nb:
        return 0.0
    sa, sb = set(na), set(nb)
    return len(sa & sb) / len(sa | sb)


MATCH_THRESHOLD = 0.60
