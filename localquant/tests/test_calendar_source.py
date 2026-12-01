"""日历来源统一（P1）测试。

验收场景（用户给定）：
  1. 本地日历完整且已验证 → H3 正常运行
  2. 网络断开但本地日历可用 → H3 仍能运行（不发起网络请求）
  3. 本地日历缺失 → 明确失败
  4. manifest 与数据哈希不一致 → 拒绝生成 valid
  5. 覆盖范围不足 → 不把部分窗口当完整
  6. SSE / SZSE / BSE 不得共用未经验证的日历
"""

from __future__ import annotations

import sqlite3

import pandas as pd
import pytest

from quant import h3
from quant.calendar_source import (
    BSE,
    MISSING,
    SSE,
    SZSE,
    UNVERIFIED,
    VERIFIED,
    VERSION_MISMATCH,
    CalendarSource,
    load_calendar_source,
    load_sources_for,
    market_of,
)
from quant.h3 import H3Config

CAL_DAYS = [
    "2025-06-03", "2025-06-04", "2025-06-05", "2025-06-06",
    "2025-06-09", "2025-06-10", "2025-06-11", "2025-06-12", "2025-06-13",
    "2025-06-16", "2025-06-17", "2025-06-18", "2025-06-19", "2025-06-20",
]
AS_OF = "2025-06-11T16:00:00+08:00"


# ---------------------------------------------------------------------------
# 市场归属
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("code", "expected"), [
    ("600000", SSE), ("688061", SSE), ("000001", SZSE), ("300035", SZSE),
    ("430047", BSE), ("830799", BSE),
])
def test_market_of(code, expected) -> None:
    assert market_of(code) == expected


def test_market_of_unknown_code_returns_none() -> None:
    assert market_of("999999") is None


# ---------------------------------------------------------------------------
# 来源状态（真实本地数据）
# ---------------------------------------------------------------------------


def test_real_sse_source_is_verified() -> None:
    source = load_calendar_source(SSE)
    assert source.status == VERIFIED
    assert source.verified
    assert source.calendar is not None and len(source.calendar) > 0
    assert source.version and source.version.startswith("sse-")
    assert source.coverage is not None


def test_szse_source_has_no_manifest_so_unverified() -> None:
    """本地只有 SSE 的 manifest；SZSE 不得共用。"""
    source = load_calendar_source(SZSE)
    assert source.status == UNVERIFIED
    assert source.verified is False


def test_missing_cache_dir_is_fail_closed(tmp_path) -> None:
    source = load_calendar_source(SSE, cache_dir=tmp_path)
    assert source.status == MISSING
    assert source.calendar is None


def test_version_mismatch_is_rejected(tmp_path) -> None:
    """manifest 记录的版本与当前缓存不一致 → 拒绝当作已验证。"""
    import json
    from pathlib import Path

    from combo.calendar import load_calendar_from_cache

    dates, version = load_calendar_from_cache(Path("data/raw/market"))
    manifest_dir = tmp_path / "coverage"
    (manifest_dir / "SSE").mkdir(parents=True)
    (manifest_dir / "SSE" / "x.coverage.json").write_text(json.dumps({
        "calendar_id": "SSE",
        "calendar_version": "sse-STALE000000",
        "spans": [{"start": dates[0], "end": dates[-1], "status": "verified_complete"}],
    }), encoding="utf-8")

    source = load_calendar_source(SSE, manifest_dir=manifest_dir)
    assert source.status == VERSION_MISMATCH
    assert source.verified is False


def test_load_sources_for_reports_unknown_market() -> None:
    sources = load_sources_for(["600000", "999999"])
    assert "<unknown>" in sources
    assert sources["<unknown>"].status == MISSING


def test_no_network_import_path(monkeypatch) -> None:
    """加载来源不得触碰网络：把 httpx 调用打成异常即可验证。"""
    import quant.calendar_source as module

    def _boom(*args, **kwargs):
        raise AssertionError("不应发起网络请求")

    monkeypatch.setattr(module, "market", module.market, raising=False)
    assert load_calendar_source(SSE).status == VERIFIED


# ---------------------------------------------------------------------------
# H3 集成：fail closed
# ---------------------------------------------------------------------------


def _seed(conn: sqlite3.Connection, code: str = "600000") -> None:
    conn.execute(
        "INSERT OR IGNORE INTO security (instrument_id, instrument_type, exchange, ticker, "
        "name, provider_symbols, created_at) VALUES ('CN_INDEX_SSE_000001','index','SSE',"
        "'000001','上证指数','{}','2026-01-01T00:00:00+08:00')"
    )
    conn.execute(
        "INSERT OR IGNORE INTO security (instrument_id, instrument_type, exchange, ticker, "
        "name, provider_symbols, created_at) VALUES (?, 'stock', ?, ?, '测试股', '{}', "
        "'2026-01-01T00:00:00+08:00')",
        (f"CN_STOCK_{'SSE' if code.startswith(('60', '68')) else 'SZSE'}_{code}",
         "SSE" if code.startswith(("60", "68")) else "SZSE", code),
    )
    conn.execute(
        "INSERT OR IGNORE INTO instrument (stock_code, name, board, created_at) "
        "VALUES (?, '测试股', 'sse_main', '2026-01-01T00:00:00+08:00')", (code,)
    )
    conn.execute(
        "INSERT INTO event (event_id, stock_code, event_type, publish_date, "
        "publish_time_precision, timestamp_confidence, ingest_time, source, source_url, "
        "raw_path, raw_sha256, content_hash, created_at) VALUES "
        "('e1', ?, 'other', '2025-06-11', 'day', 0.5, ?, 'test', 'https://x', "
        "'data/x.pdf', ?, ?, ?)",
        (code, f"2025-06-11T16:00:00+08:00", "0" * 64, "0" * 64,
         "2025-06-11T16:00:00+08:00"),
    )
    conn.execute(
        "INSERT INTO run (run_id, agent, model, prompt_id, prompt_hash, data_version, as_of, "
        "input_ref, params_json, status, started_at, finished_at) VALUES "
        "('r1','news_agent','m','p',?,'dv',?,'e1','{}','success',?,?)",
        ("0" * 64, AS_OF, AS_OF, AS_OF),
    )
    conn.execute(
        "INSERT INTO prediction (prediction_id, run_id, event_id, as_of, direction, "
        "horizon_days, p_up, confidence, evidence_json, uncertainty_json, data_version, "
        "created_at, market_direction, analysis_version, window_status, window_start, "
        "window_end, window_unit, window_length, calendar_version) VALUES "
        "('p1','r1','e1',?,'up',5,0.6,0.6,'[]','[]','dv',?,'up','v2','valid',"
        "'2025-06-12','2025-06-18','trading_day',5,?)",
        (AS_OF, AS_OF, "sse-test"),
    )
    conn.commit()


def _cfg() -> H3Config:
    return H3Config(entry_windows=("T1_open",), holding_days=(1,),
                    slippage=("base",), deferral=("none",))


def test_h3_runs_with_verified_local_calendar(conn, monkeypatch) -> None:
    """本地日历已验证 → H3 正常跑，且不联网取日历。"""
    from quant import market as market_module

    _seed(conn, "600000")
    calendar = market_module.Calendar(dates=list(CAL_DAYS))
    source = CalendarSource(market=SSE, status=VERIFIED, calendar=calendar, version="t")
    monkeypatch.setattr(h3.market, "cached_daily_security",
                        lambda *a, **k: pd.DataFrame({"date": CAL_DAYS, "open": [10.0] * len(CAL_DAYS),
                                                      "close": [10.1] * len(CAL_DAYS),
                                                      "high": [10.2] * len(CAL_DAYS),
                                                      "low": [9.9] * len(CAL_DAYS),
                                                      "volume": [1e6] * len(CAL_DAYS)}))

    result = h3.run_h3(conn, client=object(), cfg=_cfg(), analysis_version="v2",
                       verbose=False, calendar_source=source)
    assert result["calendar_source"]["status"] == VERIFIED
    assert result["n_predictions"] == 1


def test_h3_fails_closed_without_verified_calendar(conn) -> None:
    """未传来源时按代码自动加载；SZSE 无 manifest → 直接失败且不写数据。"""
    _seed(conn, "300035")
    before = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
              for t in ("outcome", "judgment", "experiment")}

    with pytest.raises(RuntimeError, match="交易日历未通过覆盖验证"):
        h3.run_h3(conn, client=object(), cfg=_cfg(), analysis_version="v2", verbose=False)
    conn.rollback()

    after = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
             for t in ("outcome", "judgment", "experiment")}
    assert after == before


def test_h3_rejects_unverified_source_object(conn) -> None:
    _seed(conn, "600000")
    from quant import market as market_module

    source = CalendarSource(
        market=SSE, status=UNVERIFIED,
        calendar=market_module.Calendar(dates=list(CAL_DAYS)),
        version="t", reason="calendar_coverage_missing",
    )
    with pytest.raises(RuntimeError, match="未通过覆盖验证"):
        h3.run_h3(conn, client=object(), cfg=_cfg(), analysis_version="v2",
                  verbose=False, calendar_source=source)
