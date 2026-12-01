"""日历数据源选择防回归（A1）。

背景：`combo/calendar.py` 曾用 `0_{code}` 拼前缀，读到的是深市个股
（0_000001 平安银行），而个股停牌日会被当成非交易日。
见 reports/MKT-DATA-AUDIT-001.md A1。

S4 直接锁定常量值：有人再改回 0_000001 就立刻失败。
"""

from __future__ import annotations

import pandas as pd
import pytest

from combo.calendar import (
    SSE_INDEX_CACHE_PREFIX,
    CalendarUnavailable,
    load_calendar_from_cache,
)


def _write(directory, name: str, dates: list[str]) -> None:
    frame = pd.DataFrame({
        "date": dates,
        "open": [10.0] * len(dates),
        "close": [10.1] * len(dates),
        "high": [10.2] * len(dates),
        "low": [9.9] * len(dates),
        "volume": [1e6] * len(dates),
    })
    frame.to_parquet(directory / f"{name}_fqt0.parquet", index=False)


# S4：常量锁定
def test_index_prefix_is_sse_index_not_stock() -> None:
    assert SSE_INDEX_CACHE_PREFIX == "1_000001", (
        "日历必须来自上证指数 1_000001；0_000001 是深市个股，会把停牌日当成非交易日"
    )


# S1：只有个股文件 → 必须失败
def test_stock_only_cache_is_rejected(tmp_path) -> None:
    _write(tmp_path, "0_000001_20250601_20250630", ["2025-06-03", "2025-06-05"])
    with pytest.raises(CalendarUnavailable):
        load_calendar_from_cache(tmp_path)


# S2：只有指数文件 → 正常加载
def test_index_only_cache_loads(tmp_path) -> None:
    _write(tmp_path, "1_000001_20250601_20250630", ["2025-06-03", "2025-06-04"])
    dates, version = load_calendar_from_cache(tmp_path)
    assert dates == ["2025-06-03", "2025-06-04"]
    assert version.startswith("sse-")


# S3：两者都有 → 只用指数；个股停牌日不得缺失
def test_stock_suspension_does_not_remove_trading_day(tmp_path) -> None:
    index_days = ["2025-06-03", "2025-06-04", "2025-06-05"]
    stock_days = ["2025-06-03", "2025-06-05"]        # 06-04 停牌
    _write(tmp_path, "1_000001_20250601_20250630", index_days)
    _write(tmp_path, "0_000001_20250601_20250630", stock_days)

    dates, _ = load_calendar_from_cache(tmp_path)
    assert dates == index_days
    assert "2025-06-04" in dates


# S5：真实数据下 2025 全年已验证，且日历覆盖远大于一个月
def test_real_calendar_covers_multiple_years() -> None:
    from pathlib import Path

    dates, version = load_calendar_from_cache(Path("data/raw/market"))
    assert len(dates) > 800
    assert dates[0] < "2024-01-01"
    assert dates[-1] > "2026-01-01"
    assert version.startswith("sse-")


def test_real_2025_manifest_is_verified() -> None:
    from pathlib import Path

    from quant.calendar_source import VERIFIED, load_calendar_source

    source = load_calendar_source("SSE")
    assert source.status == VERIFIED
    assert source.coverage is not None
    assert source.coverage.range_status("2025-01-02", "2025-12-31") == "verified_complete"
    assert source.calendar is not None and len(source.calendar) > 800


# ---------------------------------------------------------------------------
# Codex 复核意见：单文件入口不得接受个股，版本与比对必须同源
# ---------------------------------------------------------------------------


def _index_and_stock(tmp_path):
    index_days = ["2025-06-03", "2025-06-04", "2025-06-05"]
    stock_days = ["2025-06-03", "2025-06-05"]
    _write(tmp_path, "1_000001_20250601_20250630", index_days)
    _write(tmp_path, "0_000001_20250601_20250630", stock_days)
    return (tmp_path / "1_000001_20250601_20250630_fqt0.parquet",
            tmp_path / "0_000001_20250601_20250630_fqt0.parquet")


def test_stock_file_input_is_rejected(tmp_path) -> None:
    """即使个股日期与指数完全相同，也不能作为验证输入。"""
    _, stock = _index_and_stock(tmp_path)
    same_days = ["2025-06-03", "2025-06-04", "2025-06-05"]
    _write(tmp_path, "0_000002_20250601_20250630", same_days)

    from scripts.verify_calendar_coverage import verify

    with pytest.raises(SystemExit, match="拒绝非上证指数"):
        verify(
            month=None, start_iso="2025-06-01", end_iso="2025-06-30",
            dataset=tmp_path / "0_000002_20250601_20250630_fqt0.parquet",
            holidays={"2025-06-02"}, notice_id="test", notice_url="http://x",
            note="", calendar_id="SSE",
        )


def test_index_file_input_uses_same_file_set_as_version(tmp_path) -> None:
    """单文件入口归一化为整目录指数文件；版本由同一组日期算出。"""
    from combo.calendar import load_calendar_from_cache
    from scripts.verify_calendar_coverage import verify

    index, _ = _index_and_stock(tmp_path)
    manifest = verify(
        month=None, start_iso="2025-06-01", end_iso="2025-06-30",
        dataset=index, holidays={"2025-06-02"},
        notice_id="test", notice_url="http://x", note="", calendar_id="SSE",
    )

    _, runtime_version = load_calendar_from_cache(tmp_path)
    assert manifest["calendar_version"] == runtime_version
    assert len(manifest["datasets"]) == 1
    assert manifest["datasets"][0]["path"].endswith("1_000001_20250601_20250630_fqt0.parquet")


def test_version_ignores_files_outside_index_set(tmp_path) -> None:
    """新增个股文件不得改变 index 版本。"""
    from combo.calendar import load_calendar_from_cache

    _index_and_stock(tmp_path)
    _, before = load_calendar_from_cache(tmp_path)
    _write(tmp_path, "0_600000_20240101_20241231", ["2024-01-02", "2024-01-03"])
    _, after = load_calendar_from_cache(tmp_path)
    assert before == after
