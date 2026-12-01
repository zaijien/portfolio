import pytest

from scripts.score_h3_development import baseline_for, brier, direction


def test_baseline_excludes_outcomes_on_or_after_shanghai_cutoff_day():
    rows = [
        {"evaluation_exit": "2025-06-09", "label": "up"},
        {"evaluation_exit": "2025-06-10", "label": "down"},
        {"evaluation_exit": "2025-06-11", "label": "down"},
    ]
    probabilities, count = baseline_for("2025-06-09T16:00:00+00:00", rows)
    assert count == 1
    assert probabilities == {"up": 0.5, "flat": 0.25, "down": 0.25}


def test_neutral_edges_and_three_class_brier():
    assert [direction(value) for value in (-0.011, -0.01, 0.01, 0.011)] == [
        "down", "flat", "flat", "up",
    ]
    prior, count = baseline_for("2025-01-01T00:00:00+08:00", [])
    assert count == 0
    assert brier(prior, "up") == pytest.approx(2 / 3)
    assert brier({"up": 1, "flat": 0, "down": 0}, "up") == 0
