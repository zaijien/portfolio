import pytest

from store.timeutil import parse_ts
from strategies.research_qualification import require_signal_qualification, signal_qualification
from strategies.weekly_research import ReplayData, Signal


def test_reconstruction_cannot_enter_strict_announcement_group():
    data = ReplayData([], {}, {}, [], [])
    evidence = {"announcement_mode": "historically_reconstructed"}
    with pytest.raises(ValueError, match="retrospective_llm_announcement"):
        require_signal_qualification(data, evidence, "announcement_only", "strict")
    assert signal_qualification(data, evidence, "announcement_only", "exploratory")["status"] == "exploratory"
    assert require_signal_qualification(data, evidence, "market_only", "strict")["issues"] == []


def test_strict_sentiment_needs_actual_generation_evidence():
    timestamp = "2025-02-14T16:00:00+08:00"
    signal = Signal("one", "600001", parse_ts(timestamp), 1, "source")
    data = ReplayData([], {}, {}, [], [signal])
    evidence = {"sentiment_dataset": {"mode": "recorded_in_time"}}
    with pytest.raises(ValueError, match="sentiment_generation_evidence_missing"):
        require_signal_qualification(data, evidence, "sentiment_only", "strict")
    evidence["sentiment_dataset"]["recorded_times"] = {"one": timestamp}
    assert require_signal_qualification(data, evidence, "sentiment_only", "strict")["status"] == "signal_cutoffs_checked"
    evidence["sentiment_dataset"]["recorded_times"]["one"] = "2026-11-25T16:00:00+08:00"
    with pytest.raises(ValueError, match="sentiment_generation_evidence_missing"):
        require_signal_qualification(data, evidence, "sentiment_only", "strict")
