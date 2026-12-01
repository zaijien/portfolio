"""交易日历与 runner 接线测试。"""

from __future__ import annotations

from pathlib import Path

import pytest

from agents.contract import AgentReport, Evidence, Finding, PredictionClaim
from combo.calendar import CalendarUnavailable, load_calendar_from_cache, load_calendar_optional
from combo.models import ComboTask
from combo.runner import run_combo

AS_OF = "2025-06-30T15:00:00+08:00"


def test_calendar_from_cache_real_data() -> None:
    dates, version = load_calendar_from_cache(Path("data/raw/market"))
    assert len(dates) >= 5
    assert dates == sorted(dates)
    assert version.startswith("sse-")


def test_calendar_version_is_stable() -> None:
    _, v1 = load_calendar_from_cache(Path("data/raw/market"))
    _, v2 = load_calendar_from_cache(Path("data/raw/market"))
    assert v1 == v2


def test_calendar_missing_returns_none(tmp_path: Path) -> None:
    with pytest.raises(CalendarUnavailable):
        load_calendar_from_cache(tmp_path)
    assert load_calendar_optional(tmp_path) == (None, "unavailable")


def _report() -> AgentReport:
    return AgentReport(
        task_id="t", agent_name="news", agent_version="v0", as_of=AS_OF,
        findings=[Finding(key="x", summary="5 日收益 5%", value=0.05, structured={
            "predicate": "price_return", "value": 0.05, "unit": "pct",
            "measurement_basis": "close_to_close", "time_window": "5d",
            "evidence_indexes": [0],
        })],
        evidence=[Evidence(claim="行情", locator="k1", quote="5 日收益 5%",
                           source_url="https://example.com/q", quote_locatable=True)],
        uncertainty=["u"],
        predictions=[PredictionClaim(subject="s", metric="m", horizon_days=5,
                                     direction="up", falsification=["x"])],
    )


def _task() -> ComboTask:
    return ComboTask(
        logical_task_id="lt-cal", as_of=AS_OF, question="q",
        agents=["news"], required_capabilities=["news"],
        # 测试库没有证券主数据，避免外键失败；主体回退到 agent:news
        subject_instrument_id=None, event_id=None,
    )


def test_runner_resolves_window_with_calendar(conn) -> None:
    """runner 接入日历后，相对窗口应被解析并落库。"""
    calendar, version = load_calendar_from_cache(Path("data/raw/market"))

    result = run_combo(
        conn, _task(),
        agent_runner=lambda name, task: _report(),
        calendar=calendar, calendar_version=version,
    )
    claim = result.claims[0]
    assert claim.resolved_window is not None
    from quant.calendar_source import load_calendar_source

    coverage = load_calendar_source("SSE").coverage
    assert claim.resolved_window["calendar_version"] == coverage.verified_version(
        "2025-06-30", "2025-06-30", version,
    )
    assert claim.resolved_window["end"] == "2025-06-30"
    assert claim.evidence_ids  # 证据已绑定稳定 ID


def test_runner_without_calendar_marks_unresolved(conn) -> None:
    result = run_combo(conn, _task(), agent_runner=lambda name, task: _report())
    claim = result.claims[0]
    assert claim.resolved_window is None
    assert claim.comparison["metric_level"] is False
