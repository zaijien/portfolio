"""交易日历：从本地指数日线缓存生成，不联网。

为什么单独一个模块：
  - 相对窗口（`5d`）的正确性依赖交易日历，而日历会随交易所修订变化；
  - 因此 `resolved_window` 必须记录 `calendar_version`，版本一变就不复用旧窗口。

版本号取**日期集合的哈希**：缓存增删任何一天都会导致版本变化，
这比手工维护 `v1/v2` 更不容易忘记更新。
"""

from __future__ import annotations

import hashlib
from pathlib import Path

CALENDAR_ID = "SSE"
INDEX_CODE = "000001"

#: 上证指数的缓存前缀。**必须是 1_000001**：
#: 0_000001 是深市平安银行，用个股日期当日历会把停牌日当成非交易日。
#: 曾经写成 0_{code} 导致日历来源错误，见 reports/MKT-DATA-AUDIT-001.md A1。
SSE_INDEX_CACHE_PREFIX = "1_000001"


class CalendarUnavailable(RuntimeError):
    """没有可用的交易日历（缓存缺失）。"""


def _read_dates(path: Path) -> list[str]:
    import pandas as pd

    frame = pd.read_parquet(path, columns=["date"])
    return [str(value)[:10] for value in frame["date"].tolist()]


def load_calendar_from_cache(
    directory: Path,
    *,
    cache_prefix: str = SSE_INDEX_CACHE_PREFIX,
    calendar_id: str = CALENDAR_ID,
) -> tuple[list[str], str]:
    """从 `data/raw/market/0_<code>_<beg>_<end>_fqt0.parquet` 汇总交易日。

    返回 (升序日期列表, calendar_version)。没有缓存时抛 CalendarUnavailable。
    """
    directory = Path(directory)
    files = sorted(directory.glob(f"{cache_prefix}_*_fqt0.parquet"))
    if not files:
        raise CalendarUnavailable(
            f"{directory} 下没有 {cache_prefix} 的日线缓存"
            "（日历必须来自指数，不能回退到个股）"
        )

    dates: set[str] = set()
    for path in files:
        try:
            dates.update(_read_dates(path))
        except Exception:  # noqa: BLE001 - 单个坏文件不应让整体不可用
            continue
    if not dates:
        raise CalendarUnavailable("日线缓存里没有可用日期")

    ordered = sorted(dates)
    return ordered, calendar_version_of(ordered, calendar_id=calendar_id)


def calendar_version_of(dates: list[str], *, calendar_id: str = CALENDAR_ID) -> str:
    """日期集合的版本哈希。加载器与验证脚本必须共用这一实现，
    否则 manifest 的版本与运行时算出的版本可能来自不同口径。"""
    digest = hashlib.sha256("\n".join(sorted(dates)).encode("utf-8")).hexdigest()[:12]
    return f"{calendar_id.lower()}-{digest}"


def load_calendar_optional(directory: Path) -> tuple[list[str] | None, str]:
    """尽力加载：失败返回 (None, "unavailable")，由调用方决定是否降级。"""
    try:
        return load_calendar_from_cache(directory)
    except CalendarUnavailable:
        return None, "unavailable"
