from types import SimpleNamespace

import pytest

from combo.joint_forecast import JointDraft, JointEventSynthesizer, validate_draft
from combo.models import Claim


def draft(**updates):
    return JointDraft.model_validate({
        "market_before": "个股近期跑赢上证指数",
        "announcement_effect": "公告提供经营变化证据",
        "rationale": "对照公告与市场指标后判断偏平",
        "market_direction": "flat", "p_up": 0.2, "p_flat": 0.5, "p_down": 0.3,
        "parents": ["news-id", "market-id"], "uncertainty": ["缺少市场预期"],
        "invalidation_conditions": ["窗口末日收益低于 -1%"], **updates,
    })


def test_joint_forecast_requires_both_sources_and_valid_probabilities():
    sources = {"news-id": "news", "market-id": "market", "news-other": "news"}
    assert validate_draft(draft(), sources) == []
    for update in (
        {"parents": ["news-id", "news-other"]},
        {"parents": ["news-id", "made-up"]},
        {"p_up": 0.9},
        {"market_direction": "down"},
    ):
        assert validate_draft(draft(**update), sources)


def test_joint_synthesis_requires_market_before_call():
    synth = JointEventSynthesizer(
        None, event={}, news_run_id="news-run", cutoff="2025-06-11T23:59:59+08:00",
        window=SimpleNamespace(start="2025-06-12", end="2025-06-18"), announcement_evidence=[],
    )
    claim = Claim(claim_id="news-id", run_id="r", kind="fact", produced_by="news",
                  subject_id="CN_STOCK_SSE_688061", predicate="announcement_excerpt", text="公告事实")
    with pytest.raises(ValueError, match="缺少公告判断或固定市场快照判断"):
        synth(claims=[claim], task=None, run_id="r", vocab_version="test")
