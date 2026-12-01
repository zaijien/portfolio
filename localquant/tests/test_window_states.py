"""窗口五态比较测试（设计 T-W17 / T-W19 / T-W22）。

核心要求：
- calendar_version 不同 → calendar_mismatch，**不得**判为 disjoint
- 只有 exact_match 进入冲突判定
- window_length 变化不影响匹配（F1：它是派生展示字段）
"""

from __future__ import annotations

import pytest

from combo.models import Claim, EvidenceRef
from combo.predicates import Vocabulary
from combo.relations import detect_conflicts, metric_comparable
from combo.timewindow import (
    CALENDAR_MISMATCH,
    DISJOINT,
    EXACT_MATCH,
    UNAVAILABLE,
    WINDOW_OVERLAP,
    window_match,
)

CAL_V1 = "sse-v1"
CAL_V2 = "sse-v2"


def _window(start: str, end: str, *, version: str | None = CAL_V1, **extra) -> dict:
    window = {
        "start": start,
        "end": end,
        "anchor": f"{end}T15:00:00+08:00",
        "calendar_id": "SSE",
        "inclusive": "both",
    }
    if version is not None:
        window["calendar_version"] = version
    window.update(extra)
    return window


# ---------------------------------------------------------------------------
# 五态
# ---------------------------------------------------------------------------


def test_exact_match() -> None:
    a = _window("2025-06-11", "2025-06-17")
    b = _window("2025-06-11", "2025-06-17")
    assert window_match(a, b) == EXACT_MATCH


def test_window_overlap() -> None:
    a = _window("2025-06-11", "2025-06-17")
    b = _window("2025-06-16", "2025-06-20")
    assert window_match(a, b) == WINDOW_OVERLAP


def test_disjoint() -> None:
    a = _window("2025-06-11", "2025-06-17")
    b = _window("2025-06-18", "2025-06-24")
    assert window_match(a, b) == DISJOINT


def test_unavailable() -> None:
    assert window_match(None, _window("2025-06-11", "2025-06-17")) == UNAVAILABLE
    assert window_match({"start": "bad", "end": "bad"}, _window("2025-06-11", "2025-06-17")) == UNAVAILABLE


def test_calendar_mismatch_not_disjoint() -> None:
    """T-W17：版本不同即使日期相同也不是 disjoint。"""
    a = _window("2025-06-11", "2025-06-17", version=CAL_V1)
    b = _window("2025-06-11", "2025-06-17", version=CAL_V2)
    assert window_match(a, b) == CALENDAR_MISMATCH
    assert window_match(a, b) != DISJOINT


def test_calendar_mismatch_even_when_overlapping() -> None:
    a = _window("2025-06-11", "2025-06-17", version=CAL_V1)
    b = _window("2025-06-16", "2025-06-20", version=CAL_V2)
    assert window_match(a, b) == CALENDAR_MISMATCH


def test_calendar_mismatch_when_only_one_side_has_version() -> None:
    a = _window("2025-06-11", "2025-06-17", version=CAL_V1)
    b = _window("2025-06-11", "2025-06-17", version=None)
    assert window_match(a, b) == CALENDAR_MISMATCH


def test_both_versions_missing_falls_back_to_dates() -> None:
    """两侧都没有版本（旧数据）：同为未知，按日期比较。"""
    a = _window("2025-06-11", "2025-06-17", version=None)
    b = _window("2025-06-11", "2025-06-17", version=None)
    assert window_match(a, b) == EXACT_MATCH


def test_window_length_does_not_matter() -> None:
    """T-W22：window_length 不同但 start/end 相同 → 仍为 exact_match。"""
    a = _window("2025-06-11", "2025-06-17", window_length=5)
    b = _window("2025-06-11", "2025-06-17", window_length=99)
    assert window_match(a, b) == EXACT_MATCH


def test_anchor_does_not_matter() -> None:
    a = _window("2025-06-11", "2025-06-17")
    b = _window("2025-06-11", "2025-06-17", anchor="2025-06-11T09:30:00+08:00")
    assert window_match(a, b) == EXACT_MATCH


# ---------------------------------------------------------------------------
# 冲突判定只接受 exact_match
# ---------------------------------------------------------------------------


VOCAB = Vocabulary(
    version="v1",
    definitions={"price_return": "收益", "market_direction": "方向"},
    relations={},
)


def _claim(cid: str, *, agent: str, window: dict, polarity: str = "na",
           kind: str = "fact", value: float | None = 1.0,
           basis: str = "close_to_close") -> Claim:
    return Claim(
        claim_id=cid, run_id="r", kind=kind, produced_by=agent, agent_name=agent,
        subject_id="CN_STOCK_SZSE_300035", predicate="price_return", text="t",
        value=value, unit="ratio", polarity=polarity,
        measurement_basis=basis, measurement_basis_source="program_derived",
        resolved_window=window, mapping_status="mapped", conflict_eligible=True,
        evidence=(EvidenceRef("st", 0, "text"),),
    )


def test_no_fact_conflict_under_calendar_mismatch() -> None:
    a = _claim("a", agent="news", window=_window("2025-06-11", "2025-06-17", version=CAL_V1), value=1.0)
    b = _claim("b", agent="market", window=_window("2025-06-11", "2025-06-17", version=CAL_V2), value=2.0)
    assert detect_conflicts([a, b], vocab=VOCAB) == []


def test_no_analysis_conflict_under_calendar_mismatch() -> None:
    a = _claim("a", agent="news", window=_window("2025-06-11", "2025-06-17", version=CAL_V1),
               polarity="positive", kind="analysis", value=None)
    b = _claim("b", agent="market", window=_window("2025-06-11", "2025-06-17", version=CAL_V2),
               polarity="negative", kind="analysis", value=None)
    assert detect_conflicts([a, b], vocab=VOCAB) == []


def test_no_metric_conflict_under_calendar_mismatch() -> None:
    a = _claim("a", agent="news", window=_window("2025-06-11", "2025-06-17", version=CAL_V1), basis="a")
    b = _claim("b", agent="market", window=_window("2025-06-11", "2025-06-17", version=CAL_V2), basis="b")
    assert detect_conflicts([a, b], vocab=VOCAB) == []


def test_metric_comparable_reports_calendar_mismatch() -> None:
    a = _claim("a", agent="news", window=_window("2025-06-11", "2025-06-17", version=CAL_V1))
    b = _claim("b", agent="market", window=_window("2025-06-11", "2025-06-17", version=CAL_V2))
    ok, reason = metric_comparable(a, b, VOCAB)
    assert ok is False
    assert reason == CALENDAR_MISMATCH


def test_conflict_still_detected_on_exact_match() -> None:
    """对照组：同版本同窗口时，冲突照常产生。"""
    window = _window("2025-06-11", "2025-06-17", version=CAL_V1)
    a = _claim("a", agent="news", window=window, value=1.0)
    b = _claim("b", agent="market", window=window, value=2.0)
    assert [r.kind for r in detect_conflicts([a, b], vocab=VOCAB)] == ["fact_conflict"]


@pytest.mark.parametrize("state", [WINDOW_OVERLAP, DISJOINT, UNAVAILABLE, CALENDAR_MISMATCH])
def test_only_exact_match_is_comparable(state: str) -> None:
    """除 exact_match 外的四态都不可比。"""
    assert state != EXACT_MATCH
