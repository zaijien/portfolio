"""时间处理：全项目唯一时区入口。

ADR-001 约束 1：所有时间必须带时区，唯一允许 Asia/Shanghai，naive datetime 一律拒绝。

数据库中的时间一律存为 ISO 8601 字符串（含 +08:00 偏移），
因此同表内字符串的字典序等价于时间先后序，可直接用于 SQL 比较与索引。
"""

from __future__ import annotations

from datetime import date, datetime, time
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Shanghai")
MARKET_CLOSE = time(15)
FORWARD_CUTOFF = time(18)
PUBLICATION_DAY_END = time(23, 59, 59)


def cutoff_on(day: str, cutoff: time) -> datetime:
    return datetime.combine(date.fromisoformat(day), cutoff, TZ)


def now() -> datetime:
    """当前时间（带 Asia/Shanghai 时区）。"""
    return datetime.now(tz=TZ)


def iso_ts(value: datetime) -> str:
    """把 datetime 规范化为带偏移的 ISO 8601 字符串。

    拒绝 naive datetime：naive 时间无法判断是 UTC 还是本地时间，
    是未来函数与时间错位最常见的来源。
    """
    if not isinstance(value, datetime):
        raise TypeError(f"期望 datetime，得到 {type(value).__name__}")
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        raise ValueError(
            "时间必须带时区，naive datetime 一律拒绝（ADR-001 约束 1）。"
            f"得到: {value!r}"
        )
    return value.astimezone(TZ).isoformat(timespec="seconds")


def parse_ts(text: str) -> datetime:
    """解析 ISO 8601 字符串，返回 Asia/Shanghai 时区的 datetime。"""
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None or dt.tzinfo.utcoffset(dt) is None:
        raise ValueError(f"字符串缺少时区信息: {text!r}")
    return dt.astimezone(TZ)
