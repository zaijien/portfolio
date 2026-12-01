from copy import deepcopy
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from agents.sentiment_agent import DailyInput, compute_groups
from quant.market import Calendar
from store.timeutil import parse_ts
from strategies.sentiment_settlement import settle
from strategies.sentiment_study import Baseline, StudyPlan, freeze, register


GROUP_A = [f"60001{n}" for n in range(5)]
GROUP_B = [f"60002{n}" for n in range(5)]


def session_rows(ending: date) -> list[DailyInput]:
    days = [ending - timedelta(days=offset) for offset in range(34, -1, -1)]
    days = [day for day in days if day.weekday() < 5][-21:]
    result = []
    for day in days:
        returns = [0] * 10 if day != ending else [0.02] * 5 + [0.13, -0.01, -0.01, -0.01, 0]
        result.append(DailyInput.model_validate({
            "trade_date": day, "market": "SSE", "quote_source": "synthetic",
            "quote_observed_at": f"{day}T17:15:00+08:00", "benchmark": "test-index", "benchmark_change": 0,
            "groups": [
                {"id": group, "label": group, "kind": kind, "codes": codes, "membership_source": "synthetic",
                 "membership_known_at": "2025-01-02T12:00:00+08:00", "effective_from": "2025-01-02"}
                for group, kind, codes in (("A", "industry", GROUP_A), ("B", "theme", GROUP_B))
            ],
            "quotes": {code: {"change": change, "amount_cny": 100 if day != ending else 120}
                       for code, change in zip(GROUP_A + GROUP_B, returns, strict=True)},
        }))
    return result


def test_same_trend_different_breadth_changes_only_sentiment_arm():
    *history, today = session_rows(date(2025, 6, 13))
    protocol = register(StudyPlan(assignment={GROUP_A[0]: "A", GROUP_B[0]: "B"}, top_n=1),
                        registered_at=parse_ts("2025-06-12T13:00:00+08:00"))
    baseline = Baseline(source="synthetic", available_at="2025-06-13T17:30:00+08:00",
                        scores={GROUP_A[0]: 0.01, GROUP_B[0]: 0.015})
    result = freeze(today, history, baseline, protocol,
                    captured_at=parse_ts("2025-06-13T17:55:00+08:00"), prospective=False)
    assert result["mode"] == "preview"
    assert result["groups"]["A"]["relative_strength_5d"] == pytest.approx(result["groups"]["B"]["relative_strength_5d"])
    assert result["groups"]["A"]["sentiment"] == 1
    assert result["groups"]["B"]["sentiment"] == pytest.approx(-0.48)
    assert result["arms"]["baseline"]["selected"] == result["arms"]["industry_trend"]["selected"] == [GROUP_B[0]]
    assert result["arms"]["industry_sentiment"]["selected"] == [GROUP_A[0]]
    del today.quotes[GROUP_A[4]]
    assert compute_groups(today, history)["A"]["sentiment"] is None


def test_prospective_rejects_late_freeze_and_unverified_history():
    *history, today = session_rows(date(2025, 6, 13))
    protocol = register(StudyPlan(assignment={GROUP_A[0]: "A"}, top_n=1),
                        registered_at=parse_ts("2025-06-12T13:00:00+08:00"))
    baseline = Baseline(source="synthetic", available_at="2025-06-13T17:30:00+08:00", scores={GROUP_A[0]: 0.01})
    calendar = Calendar(dates=[row.trade_date.isoformat() for row in history + [today]] + ["2025-06-16"])
    source = SimpleNamespace(verified=True, calendar=calendar, version="test",
                             coverage=SimpleNamespace(verified_version=lambda *args: "test"))
    with pytest.raises(ValueError, match="超过 18:00"):
        freeze(today, history, baseline, protocol, captured_at=parse_ts("2025-06-13T18:00:01+08:00"),
               prospective=True, calendar_source=source)
    with pytest.raises(ValueError, match="20 个交易日"):
        freeze(today, history[1:], baseline, protocol, captured_at=parse_ts("2025-06-13T17:55:00+08:00"),
               prospective=True, calendar_source=source)
    result = freeze(today, history, baseline, protocol, captured_at=parse_ts("2025-06-13T17:55:00+08:00"),
                    prospective=True, calendar_source=source)
    assert result["planned_execution"] == "2025-06-16"
    assert result["status"] == "comparable"


def test_announced_future_session_does_not_need_future_price_observation():
    *history, today = session_rows(date(2026, 11, 20))
    protocol = register(StudyPlan(assignment={GROUP_A[0]: "A"}, top_n=1),
                        registered_at=parse_ts("2026-11-19T13:00:00+08:00"))
    baseline = Baseline(source="synthetic", available_at="2026-11-20T17:30:00+08:00", scores={GROUP_A[0]: 0.01})
    calendar = Calendar(dates=[row.trade_date.isoformat() for row in history + [today]])
    source = SimpleNamespace(verified=True, calendar=calendar, version="test",
                             coverage=SimpleNamespace(verified_version=lambda *args: "test"))
    result = freeze(today, history, baseline, protocol, captured_at=parse_ts("2026-11-20T17:55:00+08:00"),
                    prospective=True, calendar_source=source)
    assert result["planned_execution"] == "2026-11-23"
    assert result["planned_execution_source"].startswith("https://www.sse.com.cn/")


def test_retrospective_roster_cannot_count_as_prospective():
    *history, today = session_rows(date(2026, 11, 20))
    def reconstitute(row):
        return DailyInput.model_validate({
            **row.model_dump(), "membership_basis": "current_roster_preview",
            "quote_observed_at": "2026-11-22T09:00:00+08:00",
        })
    history = [reconstitute(row) for row in history]
    today = reconstitute(today)
    protocol = register(StudyPlan(assignment={GROUP_A[0]: "A"}, top_n=1),
                        registered_at=parse_ts("2026-11-19T13:00:00+08:00"))
    baseline = Baseline(source="synthetic", available_at="2026-11-20T17:30:00+08:00", scores={GROUP_A[0]: 0.01})
    with pytest.raises(ValueError, match="只能用于预演"):
        freeze(today, history, baseline, protocol,
               captured_at=parse_ts("2026-11-22T09:00:00+08:00"), prospective=True)


def test_settlement_uses_locked_picks_and_refuses_tampering_or_missing_quotes():
    *history, today = session_rows(date(2025, 6, 13))
    protocol = register(StudyPlan(assignment={GROUP_A[0]: "A", GROUP_B[0]: "B"}, top_n=1),
                        registered_at=parse_ts("2025-06-12T13:00:00+08:00"))
    baseline = Baseline(source="synthetic", available_at="2025-06-13T17:30:00+08:00",
                        scores={GROUP_A[0]: 0.01, GROUP_B[0]: 0.015})
    snapshot = freeze(today, history, baseline, protocol,
                      captured_at=parse_ts("2025-06-13T17:55:00+08:00"), prospective=False)
    days = ["2025-06-13", *[f"2025-06-{n}" for n in range(16, 21)]]
    calendar = SimpleNamespace(verified=True, calendar=Calendar(days), version="test",
                               coverage=SimpleNamespace(verified_version=lambda *args: "test"))
    outcomes = {"received_at": "2025-06-20T16:00:00+08:00", "rows": {
        code: {day: {"date": day, "open": 10, "close": 10 + (bump if day == days[-1] else 0),
                     "tradestatus": "1"} for day in days}
        for code, bump in (("000001", 0), (GROUP_A[0], 1), (GROUP_B[0], -1))
    }}
    as_of = parse_ts("2025-06-21T10:00:00+08:00")
    result = settle(snapshot, outcomes, calendar, settled_at=as_of)
    assert result["arms"]["industry_trend"]["orders"][0]["code"] == GROUP_B[0]
    assert result["arms"]["industry_sentiment"]["orders"][0]["date"] == days[1]
    assert result["arms"]["industry_sentiment"]["metrics"]["net_return"] > 0
    assert result["arms"]["industry_trend"]["metrics"]["net_return"] < 0
    assert result["arms"]["industry_sentiment"]["metrics"]["fees"] > 0
    altered = deepcopy(snapshot)
    altered["arms"]["industry_sentiment"]["selected"] = [GROUP_B[0]]
    with pytest.raises(ValueError, match="指纹不一致"):
        settle(altered, outcomes, calendar, settled_at=as_of)
    del outcomes["rows"][GROUP_A[0]][days[-1]]
    incomplete = settle(snapshot, outcomes, calendar, settled_at=as_of)
    assert incomplete["status"] == "incomplete" and incomplete["arms"] == {}
