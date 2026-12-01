"""Classify signal provenance before a deterministic replay starts."""

from typing import Literal

from store.timeutil import parse_ts
from strategies.weekly_research import ANNOUNCEMENT_MODES, COMPARISON_ARMS, ReplayData

ValidationMode = Literal["strict", "exploratory"]


def signal_qualification(data: ReplayData, coverage: dict, comparison: str,
                         mode: ValidationMode) -> dict:
    issues = []
    if comparison in ANNOUNCEMENT_MODES:
        if coverage.get("announcement_mode") == "historically_reconstructed":
            issues.append("retrospective_llm_announcement")
        elif data.announcements:
            recorded = coverage.get("announcements", {}).get("recorded_times", {})
            if any(recorded.get(signal.id) != signal.available_at.isoformat()
                   for signal in data.announcements):
                issues.append("announcement_time_evidence_missing")
    if any(arm in ("sentiment", "market_sentiment") for arm in COMPARISON_ARMS.get(comparison, ())):
        dataset = coverage.get("sentiment_dataset", {})
        if data.sentiment:
            if dataset.get("mode") != "recorded_in_time":
                issues.append("retrospective_or_unverified_sentiment")
            else:
                recorded = dataset.get("recorded_times", {})
                for signal in data.sentiment:
                    stamp = recorded.get(signal.id)
                    if not stamp or parse_ts(stamp) > signal.available_at:
                        issues.append("sentiment_generation_evidence_missing")
                        break
    return {"mode": mode, "status": ("exploratory" if mode == "exploratory"
                                     else "blocked" if issues else "signal_cutoffs_checked"),
            "issues": issues,
            "scope": "signal_provenance_only"}


def require_signal_qualification(data: ReplayData, coverage: dict, comparison: str,
                                 mode: ValidationMode) -> dict:
    result = signal_qualification(data, coverage, comparison, mode)
    if result["status"] == "blocked":
        raise ValueError("严格回测的信号来源不合格：" + "、".join(result["issues"]))
    return result
