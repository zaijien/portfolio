"""H3 排除路径端到端测试。

从真实入口 `run_h3` 触发，验证：
  1. 只有 window_status='valid' 的预测进入 Outcome / Judgment；
  2. unknown / unavailable / partial 被排除，且原因可追溯；
  3. 排除不改写历史 Prediction；
  4. 全部非 valid 时直接报错，不降级为「正式有效」。

行情与日历通过 monkeypatch 注入，不联网。
"""

from __future__ import annotations

import json
import sqlite3

import pandas as pd
import pytest

from quant import h3, market
from quant.h3 import H3Config

AS_OF = "2025-06-11T16:00:00+08:00"

CAL_DAYS = [
    "2025-06-03", "2025-06-04", "2025-06-05", "2025-06-06",
    "2025-06-09", "2025-06-10", "2025-06-11", "2025-06-12", "2025-06-13",
    "2025-06-16", "2025-06-17", "2025-06-18", "2025-06-19", "2025-06-20",
    "2025-06-23", "2025-06-24", "2025-06-25", "2025-06-26", "2025-06-27",
    "2025-06-30",
]


def _bars(days: list[str], *, base: float = 10.0) -> pd.DataFrame:
    rows = []
    for index, day in enumerate(days):
        price = base + index * 0.1
        rows.append({
            "date": day, "open": price, "close": price + 0.05,
            "high": price + 0.1, "low": price - 0.1, "volume": 1_000_000.0,
        })
    return pd.DataFrame(rows)


def _seed(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO security "
        "(instrument_id, instrument_type, exchange, ticker, name, provider_symbols, created_at) "
        "VALUES ('CN_INDEX_SSE_000001','index','SSE','000001','上证指数','{}',"
        "'2026-01-01T00:00:00+08:00')"
    )
    conn.execute(
        "INSERT OR IGNORE INTO security "
        "(instrument_id, instrument_type, exchange, ticker, name, provider_symbols, created_at) "
        "VALUES ('CN_STOCK_SZSE_300035','stock','SZSE','300035','中科电气','{}',"
        "'2026-01-01T00:00:00+08:00')"
    )
    conn.execute(
        "INSERT OR IGNORE INTO instrument (stock_code, name, board, created_at) "
        "VALUES ('300035','中科电气','chinext','2026-01-01T00:00:00+08:00')"
    )


def _event(conn: sqlite3.Connection, event_id: str, publish_date: str = "2025-06-11") -> None:
    conn.execute(
        "INSERT INTO event (event_id, stock_code, event_type, publish_date, "
        "publish_time_precision, timestamp_confidence, ingest_time, source, source_url, "
        "raw_path, raw_sha256, content_hash, created_at) VALUES "
        "(?,'300035','other',?,'day',0.5,?,'test','https://x','data/x.pdf', ?,?,?)",
        (event_id, publish_date, f"{publish_date}T16:00:00+08:00",
         "0" * 64, "0" * 64, f"{publish_date}T16:00:00+08:00"),
    )


def _run(conn: sqlite3.Connection, run_id: str) -> None:
    conn.execute(
        "INSERT INTO run (run_id, agent, model, prompt_id, prompt_hash, data_version, as_of, "
        "input_ref, params_json, status, started_at, finished_at) VALUES "
        "(?,'news_agent','m','p',?,'dv',?,'e','{}','success',?,?)",
        (run_id, "0" * 64, AS_OF, AS_OF, AS_OF),
    )


def _prediction(
    conn: sqlite3.Connection, pid: str, run_id: str, event_id: str,
    *, window_status: str = "valid", window_start: str | None = "2025-06-12",
    window_end: str | None = "2025-06-18", direction: str = "up",
) -> None:
    conn.execute(
        "INSERT INTO prediction (prediction_id, run_id, event_id, as_of, direction, "
        "horizon_days, p_up, confidence, evidence_json, uncertainty_json, data_version, "
        "created_at, market_direction, analysis_version, window_status, window_start, "
        "window_end, window_unit, window_length, calendar_version) "
        "VALUES (?,?,?,?,?,5,0.6,0.6,'[]','[]','dv',?,?,'v2',?,?,?,'trading_day',5,?)",
        (pid, run_id, event_id, AS_OF, direction,
         AS_OF, direction, window_status, window_start, window_end,
         "sse-test" if window_status == "valid" else None),
    )


def _cfg() -> H3Config:
    return H3Config(
        entry_windows=("T1_open",),
        holding_days=(1,),
        slippage=("base",),
        deferral=("none",),
    )


@pytest.fixture()
def fake_market(monkeypatch):
    """注入日历与行情，避免联网。"""
    import quant.h3 as h3_module

    calendar = market.Calendar(dates=list(CAL_DAYS))
    index_bars = _bars(CAL_DAYS, base=3400.0)
    stock_bars = _bars(CAL_DAYS, base=10.0)

    monkeypatch.setattr(h3_module.market, "load_calendar", lambda *a, **k: calendar)

    def _cached(conn, client, security, beg, end, adjust=0):
        return index_bars if security.instrument_type == "index" else stock_bars

    monkeypatch.setattr(h3_module.market, "cached_daily_security", _cached)
    return calendar


@pytest.fixture()
def source(fake_market):
    """已通过覆盖验证的日历来源（测试注入，不走真实 manifest）。"""
    from quant.calendar_source import VERIFIED as SRC_VERIFIED, CalendarSource
    from quant.coverage import VERIFIED as COV_VERIFIED, CoverageSpan, CoverageManifest

    manifest = CoverageManifest(
        calendar_id="SZSE", calendar_version="test",
        spans=(CoverageSpan(CAL_DAYS[0], CAL_DAYS[-1], COV_VERIFIED),),
    )
    return CalendarSource(
        market="SZSE", status=SRC_VERIFIED, calendar=fake_market,
        version="test", coverage=manifest,
    )


# ---------------------------------------------------------------------------
# 场景：只有 valid 通过
# ---------------------------------------------------------------------------


def test_only_valid_predictions_enter_outcome_and_judgment(conn, source) -> None:
    _seed(conn)
    _event(conn, "e1")
    _run(conn, "r1")
    _prediction(conn, "p-valid", "r1", "e1", window_status="valid", direction="up")
    _prediction(conn, "p-unknown", "r1", "e1", window_status="unknown",
                window_start=None, window_end=None, direction="up")
    _prediction(conn, "p-unavail", "r1", "e1", window_status="unavailable",
                window_start=None, window_end=None, direction="up")
    _prediction(conn, "p-partial", "r1", "e1", window_status="partial",
                window_end=None, direction="up")
    conn.commit()

    result = h3.run_h3(conn, client=object(), cfg=_cfg(), analysis_version="v2",
                       verbose=False, calendar_source=source)

    assert result["n_predictions"] == 1
    assert [p["prediction_id"] for p in result["signals"]] == ["p-valid"]

    outcome_pids = {r[0] for r in conn.execute("SELECT DISTINCT prediction_id FROM outcome")}
    judgment_pids = {r[0] for r in conn.execute("SELECT DISTINCT prediction_id FROM judgment")}
    assert outcome_pids == {"p-valid"}
    assert judgment_pids <= {"p-valid"}

    # 排除原因可追溯
    exp = conn.execute(
        "SELECT sample_def_json FROM experiment WHERE experiment_id=?",
        (result["experiment_id"],),
    ).fetchone()
    meta = json.loads(exp[0])
    assert meta["n_excluded_by_window"] == 3
    assert meta["excluded_reasons"] == {"unknown": 1, "unavailable": 1, "partial": 1}


def test_excluded_predictions_are_not_modified(conn, source) -> None:
    _seed(conn)
    _event(conn, "e1")
    _run(conn, "r1")
    _prediction(conn, "p-valid", "r1", "e1", direction="up")
    _prediction(conn, "p-unknown", "r1", "e1", window_status="unknown",
                window_start=None, window_end=None, direction="up")
    conn.commit()

    before = {
        r["prediction_id"]: dict(r)
        for r in conn.execute("SELECT * FROM prediction")
    }
    h3.run_h3(conn, client=object(), cfg=_cfg(), analysis_version="v2",
              verbose=False, calendar_source=source)
    after = {
        r["prediction_id"]: dict(r)
        for r in conn.execute("SELECT * FROM prediction")
    }

    assert before == after          # 排除不改写历史预测


# ---------------------------------------------------------------------------
# 场景：全部非 valid → 直接报错，不降级
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", ["unknown", "unavailable", "partial"])
def test_all_non_valid_raises_with_reason(conn, fake_market, status: str) -> None:
    _seed(conn)
    _event(conn, "e1")
    _run(conn, "r1")
    _prediction(conn, "p1", "r1", "e1", window_status=status,
                window_start=None if status != "partial" else "2025-06-12",
                window_end=None, direction="up")
    conn.commit()

    with pytest.raises(RuntimeError) as excinfo:
        h3.run_h3(conn, client=object(), cfg=_cfg(), analysis_version="v2", verbose=False)
    message = str(excinfo.value)
    assert "没有可正式评估的预测" in message
    assert status in message

    # 不产生任何 outcome / judgment / experiment 记录
    assert conn.execute("SELECT COUNT(*) FROM outcome").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM judgment").fetchone()[0] == 0


# ---------------------------------------------------------------------------
# 场景：未验证日历不得被当作 valid
# ---------------------------------------------------------------------------


def test_unverified_calendar_window_cannot_be_valid() -> None:
    """窗口状态由 quant.windows 依据 manifest 判定：无覆盖 → unavailable。"""
    from quant.windows import UNAVAILABLE, forward_window

    result = forward_window(
        event_date="2025-06-11", horizon=5,
        calendar=CAL_DAYS, calendar_version="sse-test", coverage=None,
    )
    assert result.status == UNAVAILABLE
    assert result.reason == "calendar_coverage_unknown"


def test_known_gap_cannot_be_valid() -> None:
    from quant.coverage import KNOWN_GAP
    from quant.windows import UNAVAILABLE, forward_window
    from tests.window_fixtures import coverage_for

    result = forward_window(
        event_date="2025-06-11", horizon=5, calendar=CAL_DAYS,
        calendar_version="sse-test",
        coverage=coverage_for(CAL_DAYS, status=KNOWN_GAP),
    )
    assert result.status == UNAVAILABLE
    assert result.reason == "calendar_gap"


# ---------------------------------------------------------------------------
# 场景：valid 不被误排除
# ---------------------------------------------------------------------------


def test_valid_prediction_is_not_wrongly_excluded(conn, source) -> None:
    _seed(conn)
    _event(conn, "e1")
    _run(conn, "r1")
    _prediction(conn, "p-valid", "r1", "e1", direction="up")
    conn.commit()

    result = h3.run_h3(conn, client=object(), cfg=_cfg(), analysis_version="v2",
                       verbose=False, calendar_source=source)
    assert result["n_predictions"] == 1
    assert result["n_signals"] == 1
    assert result["n_outcomes"] > 0


# ---------------------------------------------------------------------------
# 重试与历史重跑（补充：静态审计之外要有动态证据）
# ---------------------------------------------------------------------------


def _counts(conn) -> dict[str, int]:
    return {
        t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        for t in ("prediction", "outcome", "judgment", "experiment")
    }


def test_rerun_is_idempotent(conn, source) -> None:
    """重复执行不应产生重复 outcome/judgment（插入吞 IntegrityError）。"""
    _seed(conn)
    _event(conn, "e1")
    _run(conn, "r1")
    _prediction(conn, "p-valid", "r1", "e1", direction="up")
    conn.commit()

    first = h3.run_h3(conn, client=object(), cfg=_cfg(), analysis_version="v2",
                      verbose=False, calendar_source=source)
    after_first = _counts(conn)

    second = h3.run_h3(conn, client=object(), cfg=_cfg(), analysis_version="v2",
                       verbose=False, calendar_source=source)
    after_second = _counts(conn)

    assert first["experiment_id"] == second["experiment_id"]
    assert after_second == after_first          # 没有新增行
    assert second["n_inserted"] == 0            # 全部被识别为已存在


def test_failure_midway_then_retry_has_no_duplicates(conn, source, monkeypatch) -> None:
    """中途异常后回滚并重跑，不产生重复行、不留下不一致状态。"""
    _seed(conn)
    _event(conn, "e1")
    _run(conn, "r1")
    _prediction(conn, "p-valid", "r1", "e1", direction="up")
    conn.commit()

    # 需要至少两次 simulate_one 调用，才能制造「中途」失败
    cfg = H3Config(entry_windows=("T1_open",), holding_days=(1, 2),
                   slippage=("base",), deferral=("none",))
    original = h3.simulate_one
    calls = {"n": 0}

    def _boom(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] > 1:
            raise RuntimeError("injected failure")
        return original(*args, **kwargs)

    monkeypatch.setattr(h3, "simulate_one", _boom)
    with pytest.raises(RuntimeError, match="injected failure"):
        h3.run_h3(conn, client=object(), cfg=cfg, analysis_version="v2",
                  verbose=False, calendar_source=source)
    conn.rollback()

    monkeypatch.setattr(h3, "simulate_one", original)
    retry = h3.run_h3(conn, client=object(), cfg=cfg, analysis_version="v2",
                      verbose=False, calendar_source=source)

    outcome_total, outcome_distinct = conn.execute(
        "SELECT COUNT(*), COUNT(DISTINCT outcome_id) FROM outcome"
    ).fetchone()
    judgment_total, judgment_distinct = conn.execute(
        "SELECT COUNT(*), COUNT(DISTINCT judgment_id) FROM judgment"
    ).fetchone()

    assert outcome_total == outcome_distinct     # 无重复
    assert judgment_total == judgment_distinct
    assert retry["n_inserted"] > 0
    # 所有 outcome 都属于唯一的 valid 预测
    pids = {r[0] for r in conn.execute("SELECT DISTINCT prediction_id FROM outcome")}
    assert pids == {"p-valid"}
