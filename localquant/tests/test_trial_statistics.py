from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

import numpy as np
import pytest

from strategies.trial_ledger import TrialLedger
from strategies.trial_statistics import Label, TrialPlan, audit_returns, split_labels


def plan_and_dates():
    first = date(2024, 1, 1)
    calendar = [(first + timedelta(days=i)).isoformat() for i in range(320)
                if (first + timedelta(days=i)).weekday() < 5]
    plan = TrialPlan(hypothesis="fixed test", failure_condition="no positive paired returns",
                     candidates=["flat", "signal", "loser"], comparison="market_only", benchmark="index",
                     folds=[{"train": {"start": calendar[0], "end": calendar[24]},
                             "validation": {"start": calendar[25], "end": calendar[-1]}}],
                     block_sessions=5, bootstrap_draws=399, seed=67, selection_history_complete=True,
                     neighbors={"signal": ["flat", "loser"]})
    return plan, calendar


def test_family_bootstrap_deterministic_signal_and_gate_missing_candidate():
    plan, calendar = plan_and_dates()
    rng = np.random.default_rng(136)
    flat = rng.normal(0, 0.004, len(calendar))
    flat -= flat.mean()
    panel = {key: {day: float(value) for day, value in zip(calendar, values, strict=True)}
             for key, values in zip(plan.candidates, (flat, flat * 0.94 + 0.006, flat * 1.1 - 0.006), strict=True)}
    checked = audit_returns(plan, panel, calendar)
    assert checked == audit_returns(plan, panel, calendar)
    assert checked["status"] == "passed"
    assert checked["candidates"]["signal"]["family_adjusted_p"] < 0.05
    assert not checked["candidates"]["loser"]["passed"]
    assert checked["dsr"]["status"] == "diagnostic"
    assert checked["pbo"]["splits"] == 70 and checked["pbo"]["probability"] == 0
    assert "signal" in checked["neighbors"]
    assert audit_returns(plan.model_copy(update={"selection_history_complete": False}), panel, calendar)["status"] == "unqualified_search_history"
    del panel["flat"][calendar[-1]]
    assert audit_returns(plan, panel, calendar)["status"] == "unqualified_returns"
    del panel["loser"]
    assert audit_returns(plan, panel, calendar)["status"] == "candidate_set_mismatch"


def test_temporal_labels_remove_actual_late_dates_and_session_embargo():
    plan, calendar = plan_and_dates()
    payload = plan.model_dump(mode="json")
    payload.update(embargo_sessions=1, folds=[
        {"train": {"start": calendar[0], "end": calendar[4]}, "validation": {"start": calendar[5], "end": calendar[6]}},
        {"train": {"start": calendar[6], "end": calendar[9]}, "validation": {"start": calendar[10], "end": calendar[12]}}])
    plan = TrialPlan.model_validate(payload)

    def label(id_, signal, ends, arrives):
        return Label(id=id_, signal_day=calendar[signal], observation_end=calendar[ends],
                     available_at=calendar[arrives] + "T16:00:00+08:00")

    results = split_labels(plan, calendar, [
        label("crosses", 3, 5, 5), label("late", 2, 3, 5), label("past", 2, 3, 4),
        label("embargoed", 7, 8, 8), label("next", 8, 8, 9)])
    assert results[0]["retained"] == ["past"]
    assert set(results[0]["rejected"].values()) == {"label_crosses_validation_boundary"}
    assert results[1]["retained"] == ["next"]
    assert results[1]["rejected"] == {"embargoed": "post_validation_embargo"}


def test_autocorrelated_null_candidates_do_not_pass():
    plan, calendar = plan_and_dates()
    rng = np.random.default_rng(29)
    innovations = rng.normal(0, 0.002, len(calendar))
    dependent = np.zeros(len(calendar))
    for i in range(1, len(calendar)):
        dependent[i] = 0.8 * dependent[i - 1] + innovations[i]
    dependent -= dependent[25:].mean() + 0.001
    panel = {name: dict(zip(calendar, (dependent - offset).tolist(), strict=True))
             for name, offset in zip(plan.candidates, (0, 0.001, 0.002), strict=True)}
    checked = audit_returns(plan, panel, calendar)
    assert checked["status"] == "failed"
    assert all(row["status"] == "serial_dependence_or_variance" for row in checked["dsr"]["candidates"].values())


def test_ledger_is_idempotent_and_holdout_claim_is_exclusive(tmp_path):
    ledger = TrialLedger(tmp_path / "trials.db")
    attempts = [{"id": "a", "status": "completed", "trial_outcomes": {"3": "available"}},
                {"id": "b", "status": "failed"}, {"id": "c", "status": "interrupted"},
                {"id": "d", "status": "completed", "trial_outcomes": {"3": "available"}}]
    for attempt in attempts:
        attempt.update(experiment_id="alpha", request={"comparison": "market_only"},
                       created_at="2025-01-01T15:00:00+08:00", strategy_id="x", inputs_file_sha256="z")
        ledger.record(attempt)
        ledger.record(attempt)
    history = TrialLedger(ledger.path).history("alpha")
    assert history["status_counts"] == {"completed": 2, "failed": 1, "interrupted": 1}
    assert len(history["events"]) == 4 and history["repeat_reports"] == 1
    ledger.record({**attempts[1], "id": "later", "status": "queued"})
    assert ledger.history("alpha", through=history["through"]) == history

    def claim(registration):
        try:
            TrialLedger(ledger.path).mark_holdout("same", registration, "opening")
            return registration
        except ValueError:
            return None

    with ThreadPoolExecutor(max_workers=2) as executor:
        accepted = [value for value in executor.map(claim, ["one", "two"]) if value]
    assert len(accepted) == 1
    ledger.mark_holdout("same", accepted[0], "read", "identical_rows")
    ledger.mark_holdout("different_tape", "three", "opening")
    with pytest.raises(ValueError, match="已登记使用"):
        ledger.mark_holdout("different_tape", "three", "read", "identical_rows")


def test_opening_stress_replays_weekly_frozen_rules():
    from agents.strategy_research import ResearchPlan, research
    from scripts.audit_research_trials import ArchivePlan, _stress
    from strategies.weekly_research import StrategyRules
    from test_strategy_research import fixture_data

    data = fixture_data()
    rules = StrategyRules(lookback=5, top_n=1)
    report = research(data, {}, start=data.days[5], end=data.days[-1], goal="", initial_cash=10_000,
                      approved_plan=ResearchPlan(hypothesis="price", rules=rules), comparison="market_only")
    first, *_ = [row for row in report["arms"]["market"]["orders"] if row["status"] == "simulated_fill"]
    scenario = {"day": first["date"], "code": first["code"]}
    plan = ArchivePlan(hypothesis="opening stress", failure_condition="entry disappears", comparison="market_only",
                       candidates=["market", "other"], benchmark="price_index_first_open",
                       purpose="engineering", data_sha256="a" * 64, approved_rules=rules.model_dump(),
                       experiment_id="b" * 32, block_sessions=2, seed=4,
                       folds=[{"train": {"start": data.days[0], "end": data.days[4]},
                               "validation": {"start": data.days[5], "end": data.days[-1]}}],
                       stress=[{"kind": "halt", **scenario}, {"kind": "opening_gap", "gap": 0.12, **scenario}])
    rows = _stress(plan, report, {"data": report["frozen_inputs"]})
    assert [row["status"] for row in rows] == ["replayed", "replayed"]
    assert rows[0]["orders_on_day"][0]["reason"] == "missing_open_or_previous_close"
    assert rows[1]["orders_on_day"][0]["status"] == "blocked"
    assert first["status"] == "simulated_fill"
