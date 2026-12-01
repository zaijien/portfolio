import pytest

from scripts.run_joint_adjustment import Adjustment, adjusted_probabilities, validate_update


def test_unclear_announcement_cannot_change_market_probabilities():
    common = {"novelty": "unclear", "explanation": "缺少原有披露对照", "market_expectation_limit": "未知",
              "announcement_ids": ["p1-x1"]}
    base = {"up": 0.30, "flat": 0.35, "down": 0.35}
    still = Adjustment(**common, amount=0)
    assert not validate_update(still, {"p1-x1"})
    assert adjusted_probabilities(base, still) == base
    assert validate_update(Adjustment(**common, from_side="up", to_side="down", amount=0.05), {"p1-x1"})


def test_adjustment_transfers_only_available_probability():
    draft = Adjustment(novelty="new", explanation="公告新增金额", market_expectation_limit="未知",
                       announcement_ids=["p1-x1"], from_side="up", to_side="down", amount=0.10)
    base = {"up": 0.05, "flat": 0.35, "down": 0.60}
    assert adjusted_probabilities(base, draft) == pytest.approx({"up": 0, "flat": 0.35, "down": 0.65})
    assert validate_update(draft, {"not-input"})
