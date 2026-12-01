"""预测窗口落库测试（M1b）。

覆盖：
- `repo.insert_prediction` 能写入 7 个窗口列
- 不传窗口时保持 NULL（旧行为不变）
- news 的 `prediction_window` 从**发布日**起算前向窗口
- 缺发布日 / 缺日历 / 日历不足 → 空列 + 原因，**不回退到 as_of**
- `information_cutoff` 的时间选择
"""

from __future__ import annotations

import pytest

from agents.news_agent import information_cutoff, prediction_window
from store import repo
from tests.window_fixtures import coverage_for

AS_OF = "2025-06-30T15:00:00+08:00"
PUBLISH = "2025-06-11"

CAL = [
    "2025-06-04", "2025-06-05", "2025-06-06", "2025-06-09", "2025-06-10",
    "2025-06-11", "2025-06-12", "2025-06-13", "2025-06-16", "2025-06-17",
    "2025-06-18", "2025-06-19", "2025-06-20",
]

COV = coverage_for(CAL)


def _event(conn) -> None:
    conn.execute(
        "INSERT INTO event (event_id, stock_code, event_type, publish_date, "
        "publish_time_precision, timestamp_confidence, ingest_time, source, source_url, "
        "raw_path, raw_sha256, content_hash, created_at) VALUES "
        "('e1','300035','other','2025-06-11','day',0.5,'2025-06-11T16:00:00+08:00',"
        "'test','https://x','data/x.pdf', ?, ?, '2025-06-11T16:00:00+08:00')",
        ("0" * 64, "0" * 64),
    )
    conn.commit()


def _run(conn) -> str:
    return repo.insert_run(
        conn, agent="news_agent", model="m", model_version=None, prompt_id="p",
        prompt_hash="0" * 64, data_version="dv", as_of=AS_OF, input_ref="e1",
        params={}, tokens_in=None, tokens_out=None, cost_usd=None,
        cache_hit=False, latency_ms=0, status="success",
    )


def _prediction(conn, run_id: str, **window) -> str:
    return repo.insert_prediction(
        conn, run_id=run_id, event_id="e1", as_of=AS_OF, direction="down",
        horizon_days=5, p_up=0.2, confidence=0.6,
        evidence=[{"claim": "c", "locator": "l", "quote": "q", "quote_locatable": True}],
        uncertainty=[], data_version="dv", market_direction="down",
        analysis_version="v2", **window,
    )


# ---------------------------------------------------------------------------
# 写入与读取
# ---------------------------------------------------------------------------


def test_insert_prediction_persists_window_columns(conn) -> None:
    _event(conn)
    run_id = _run(conn)
    pid = _prediction(
        conn, run_id,
        window_type="forward", window_start="2025-06-11", window_end="2025-06-17",
        window_unit="trading_day", window_length=5, calendar_version="sse-test",
        information_cutoff_at="2025-06-11T23:59:59+08:00",
    )
    conn.commit()
    row = conn.execute("SELECT * FROM prediction WHERE prediction_id=?", (pid,)).fetchone()
    assert row["window_type"] == "forward"
    assert row["window_start"] == "2025-06-11"
    assert row["window_end"] == "2025-06-17"
    assert row["window_unit"] == "trading_day"
    assert row["window_length"] == 5
    assert row["calendar_version"] == "sse-test"
    assert row["information_cutoff_at"] == "2025-06-11T23:59:59+08:00"


def test_insert_prediction_without_window_keeps_null(conn) -> None:
    _event(conn)
    run_id = _run(conn)
    pid = _prediction(conn, run_id)
    conn.commit()
    row = conn.execute("SELECT * FROM prediction WHERE prediction_id=?", (pid,)).fetchone()
    for column in ("window_type", "window_start", "window_end", "window_unit",
                   "window_length", "calendar_version", "information_cutoff_at"):
        assert row[column] is None


def test_window_length_must_be_positive(conn) -> None:
    run_id = _run(conn)
    with pytest.raises(Exception):
        _prediction(conn, run_id, window_length=0)


# ---------------------------------------------------------------------------
# 窗口计算：从发布日起算
# ---------------------------------------------------------------------------


def test_prediction_window_is_forward_from_publish_date() -> None:
    columns, notes = prediction_window(
        publish_date=PUBLISH, horizon_days=5, as_of=AS_OF,
        calendar=CAL, calendar_version="sse-test", coverage=COV,
    )
    assert columns["window_type"] == "forward"
    assert columns["window_start"] == "2025-06-12"   # 事件当日不计入
    assert columns["window_end"] == "2025-06-18"     # 12/13/16/17/18，跨周末
    assert columns["window_length"] == 5
    assert columns["calendar_version"] == "sse-test"
    assert notes == []


def test_prediction_window_differs_from_as_of_backward_window() -> None:
    """同样的 5 天，从发布日前向算 ≠ 从 as_of 向后算。"""
    columns, _ = prediction_window(
        publish_date=PUBLISH, horizon_days=5, as_of=AS_OF,
        calendar=CAL, calendar_version="sse-test", coverage=COV,
    )
    assert columns["window_start"] == "2025-06-12"
    assert columns["window_end"] == "2025-06-18"


def test_prediction_window_requires_publish_date() -> None:
    columns, notes = prediction_window(
        publish_date=None, horizon_days=5, as_of=AS_OF,
        calendar=CAL, calendar_version="sse-test", coverage=COV,
    )
    assert columns == {"window_status": "unavailable"}
    assert notes == ["window_anchor_missing"]


def test_prediction_window_requires_calendar() -> None:
    columns, notes = prediction_window(
        publish_date=PUBLISH, horizon_days=5, as_of=AS_OF,
        calendar=None, calendar_version="unavailable",
    )
    assert columns == {"window_status": "unavailable"}
    assert notes == ["calendar_coverage_unknown"]


def test_prediction_window_insufficient_future_days() -> None:
    columns, notes = prediction_window(
        publish_date="2025-06-18", horizon_days=5, as_of=AS_OF,
        calendar=CAL, calendar_version="sse-test", coverage=COV,
    )
    assert columns["window_status"] == "partial"
    assert columns["window_start"] == "2025-06-19"
    assert columns["window_end"] is None


def test_prediction_window_rejects_publish_after_as_of() -> None:
    columns, notes = prediction_window(
        publish_date="2025-06-18", horizon_days=2, as_of="2025-06-17T15:00:00+08:00",
        calendar=CAL, calendar_version="sse-test", coverage=COV,
    )
    # 事件晚于预测时刻 → 未来信息，拒绝
    assert columns == {"window_status": "unavailable"}
    assert notes == ["event_after_as_of"]


# ---------------------------------------------------------------------------
# information_cutoff
# ---------------------------------------------------------------------------


def test_information_cutoff_prefers_exact_time() -> None:
    assert information_cutoff(
        publish_date="2025-06-11", publish_time="2025-06-11T18:05:00+08:00"
    ) == "2025-06-11T18:05:00+08:00"


def test_information_cutoff_with_date_only_uses_end_of_day() -> None:
    """只有日期时不声称上午可得，保守取当天结束。"""
    assert information_cutoff(
        publish_date="2025-06-11", publish_time=None
    ) == "2025-06-11T23:59:59+08:00"


def test_information_cutoff_missing() -> None:
    assert information_cutoff(publish_date=None, publish_time=None) is None
