"""统一窗口与 window_status 测试（设计 W1–W19 核心）。

规则（D1–D4）：
- 窗口严格晚于事件日（事件当日不计入）
- 周末/节假日锚点保留真实日期，从下一个交易日起算
- 终点超出日历 → partial（end=NULL），不是拒绝
- 锚点越界 → unavailable（fail closed），禁止静默平移
"""

from __future__ import annotations

import pytest

from tests.window_fixtures import coverage_for
from quant.windows import (
    PARTIAL,
    UNAVAILABLE,
    VALID,
    first_trading_day_after,
    forward_window,
    is_formally_evaluable,
)

CAL = [
    "2025-06-03", "2025-06-04", "2025-06-05", "2025-06-06",
    "2025-06-09", "2025-06-10", "2025-06-11", "2025-06-12", "2025-06-13",
    "2025-06-16", "2025-06-17", "2025-06-18", "2025-06-19", "2025-06-20",
    "2025-06-23", "2025-06-24", "2025-06-25", "2025-06-26", "2025-06-27",
    "2025-06-30",
]
VER = "sse-test"


def _win(event_date: str, horizon: int = 5, *, calendar=CAL, version=VER, coverage=...):
    cov = coverage_for(CAL) if coverage is ... else coverage
    return forward_window(event_date=event_date, horizon=horizon,
                          calendar=calendar, calendar_version=version,
                          coverage=cov)


# ---------------------------------------------------------------------------
# 起点规则（D1/D2）
# ---------------------------------------------------------------------------


def test_tuesday_event_starts_wednesday() -> None:
    r = _win("2025-06-10")
    assert r.status == VALID
    assert r.start == "2025-06-11"      # 事件当日不计入
    assert r.end == "2025-06-17"


def test_saturday_event_starts_monday() -> None:
    r = _win("2025-06-07")
    assert r.status == VALID
    assert r.start == "2025-06-09"


def test_sunday_event_starts_monday() -> None:
    r = _win("2025-06-08")
    assert r.status == VALID
    assert r.start == "2025-06-09"


def test_friday_event_starts_monday() -> None:
    r = _win("2025-06-06")
    assert r.status == VALID
    assert r.start == "2025-06-09"


def test_event_day_never_included() -> None:
    for day in ("2025-06-10", "2025-06-11", "2025-06-12"):
        r = _win(day)
        assert r.start > day


def test_first_trading_day_after_is_strict() -> None:
    assert first_trading_day_after("2025-06-10", CAL) == "2025-06-11"
    assert first_trading_day_after("2025-06-07", CAL) == "2025-06-09"
    assert first_trading_day_after("2025-06-30", CAL) is None


# ---------------------------------------------------------------------------
# 边界（D3/D4）
# ---------------------------------------------------------------------------


def test_partial_when_future_days_insufficient() -> None:
    r = _win("2025-06-26")
    assert r.status == PARTIAL
    assert r.start == "2025-06-27"
    assert r.end is None                 # 不得编造终点
    assert r.reason == "insufficient_future_days"
    assert r.available_days == 2


def test_anchor_before_calendar_is_unavailable() -> None:
    """曾经会被静默平移到日历首日（WINDOW-AUDIT-001 C4）。"""
    r = _win("2025-05-21")
    assert r.status == UNAVAILABLE
    assert r.reason == "calendar_before_anchor"
    assert r.start is None


def test_anchor_after_calendar_is_unavailable() -> None:
    r = _win("2025-07-16")
    assert r.status == UNAVAILABLE
    assert r.reason == "calendar_after_anchor"


def test_anchor_on_last_day_has_no_future_day() -> None:
    r = _win("2025-06-30")
    assert r.status == UNAVAILABLE
    assert r.reason == "no_trading_day_after_anchor"


def test_empty_calendar_is_unavailable() -> None:
    r = _win("2025-06-10", calendar=[], version=VER, coverage=None)
    assert r.status == UNAVAILABLE
    assert r.reason == "calendar_coverage_unknown"


def test_missing_calendar_version_is_unavailable() -> None:
    r = _win("2025-06-10", version=None)
    assert r.status == UNAVAILABLE
    assert r.reason == "calendar_coverage_unknown"


def test_bad_horizon() -> None:
    assert _win("2025-06-10", 0).reason == "horizon_invalid"


def test_unparseable_anchor() -> None:
    r = _win("not-a-date")
    assert r.status == UNAVAILABLE
    assert r.reason == "anchor_unparseable"


# ---------------------------------------------------------------------------
# 正式评估门禁
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("status", "ok"), [
    (VALID, True), (PARTIAL, False), (UNAVAILABLE, False), (None, False),
    ("unknown", False),
])
def test_formally_evaluable(status, ok) -> None:
    assert is_formally_evaluable(status) is ok


# ---------------------------------------------------------------------------
# H3 与 combo 一致（同一入口）
# ---------------------------------------------------------------------------


def test_h3_and_combo_share_same_start() -> None:
    """H3 的 T1 入场起点必须等于统一窗口的 start。"""
    from quant.h3 import _shift
    from quant import market

    cal = market.Calendar(dates=list(CAL))
    for event_day in ("2025-06-10", "2025-06-07", "2025-06-08"):
        base = first_trading_day_after(event_day, cal.dates)
        h3_t1 = _shift(cal, base, 0)
        assert h3_t1 == _win(event_day).start
