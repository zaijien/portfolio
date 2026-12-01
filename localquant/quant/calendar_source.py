"""交易日历来源统一（P1）。

问题：combo 与 H3 各有一套日历获取方式——
combo 读本地缓存 + coverage manifest，H3 按任意区间向外部拉取。
后果：
  1. 同一段日期可能用到不同版本的日历；
  2. 外部数据源更新后，同一任务重跑可能得到不同窗口；
  3. 网络不可用时 H3 用不上已经存在的本地数据。

本模块提供**唯一入口**：按市场读取本地缓存日历 + 覆盖 manifest，
并给出可验证状态。fail closed：任何一项不满足都不返回 verified。

状态：
  verified          缓存存在、manifest 存在、版本一致
  unverified        有缓存但没有 manifest（覆盖未验证）
  version_mismatch  manifest 的 calendar_version 与当前缓存不一致
  missing           本地缓存缺失
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from quant import market
from quant.coverage import VERIFIED as VERIFIED_SPAN, CoverageManifest, bind_coverage, find_manifest

SSE = "SSE"
SZSE = "SZSE"
BSE = "BSE"

VERIFIED = "verified"
UNVERIFIED = "unverified"
VERSION_MISMATCH = "version_mismatch"
MISSING = "missing"

DEFAULT_CACHE_DIR = Path(__file__).resolve().parent.parent / "data" / "raw" / "market"


@dataclass(frozen=True)
class CalendarSource:
    market: str
    status: str
    calendar: market.Calendar | None = None
    version: str | None = None
    coverage: CoverageManifest | None = None
    reason: str | None = None

    @property
    def verified(self) -> bool:
        return self.status == VERIFIED and self.calendar is not None


def market_of(stock_code: str) -> str | None:
    """由股票代码判断所属市场。未知板块返回 None（不猜）。"""
    code = str(stock_code)
    if code.startswith(("60", "68")):
        return SSE
    if code.startswith(("00", "30")):
        return SZSE
    if code.startswith(("4", "8")):
        return BSE
    return None


def load_calendar_source(
    market_name: str,
    *,
    cache_dir: str | Path | None = None,
    manifest_dir: str | Path | None = None,
) -> CalendarSource:
    """按市场读取本地日历与覆盖状态。

    只读本地文件，**不发起网络请求**。
    """
    from combo.calendar import CalendarUnavailable, load_calendar_from_cache

    if market_name != SSE:
        return CalendarSource(market=market_name, status=UNVERIFIED, reason="no_exchange_calendar_source")
    directory = Path(cache_dir) if cache_dir else DEFAULT_CACHE_DIR
    try:
        dates, version = load_calendar_from_cache(directory)
    except CalendarUnavailable as exc:
        return CalendarSource(
            market=market_name, status=MISSING, reason=str(exc)[:200],
        )

    manifest = find_manifest(market_name, directory=manifest_dir)
    if manifest is None:
        return CalendarSource(
            market=market_name, status=UNVERIFIED, version=version,
            calendar=market.Calendar(dates=dates),
            reason="calendar_coverage_missing",
        )
    coverage = bind_coverage(manifest, dates, version, calendar_id=market_name, source_secid=market.INDEX_SECID)
    if coverage is None or not any(span.status == VERIFIED_SPAN for span in coverage.spans):
        return CalendarSource(
            market=market_name, status=VERSION_MISMATCH, version=version,
            calendar=market.Calendar(dates=dates), coverage=coverage,
            reason=(
                f"manifest 记录 {manifest.calendar_version}，"
                f"当前缓存 {version}；哈希不一致，拒绝当作已验证"
            ),
        )

    return CalendarSource(
        market=market_name, status=VERIFIED, version=version,
        calendar=market.Calendar(dates=dates), coverage=coverage,
    )


def load_sources_for(stock_codes: list[str], **kwargs) -> dict[str, CalendarSource]:
    """按涉及的股票代码加载各自市场的日历来源。"""
    markets = sorted({m for m in (market_of(code) for code in stock_codes) if m})
    unknown = [code for code in stock_codes if market_of(code) is None]
    sources = {name: load_calendar_source(name, **kwargs) for name in markets}
    if unknown:
        sources["<unknown>"] = CalendarSource(
            market="<unknown>", status=MISSING,
            reason=f"无法判断市场归属的代码: {sorted(set(unknown))[:5]}",
        )
    return sources
