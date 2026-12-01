from types import SimpleNamespace
import json

import httpx
import pytest
from pydantic import ValidationError

from models.deepseek import DeepSeekAdapter, ModelOutputError, load_prompt
from scripts import run_h3_probability_pilot as pilot


def draft(**changes):
    return {
        "event_type": "other", "market_direction": "up", "p_up": 0.6, "p_flat": 0.3, "p_down": 0.1,
        "horizon_days": 5, "magnitude": "small", "evidence": [
            {"claim": "收入变化", "quote": "公司预计年度营业收入同比增长", "locator": "公告正文"},
        ],
        "uncertainty": ["未披露完整财务数据"], "invalidation_conditions": ["公司随后下修此次收入预测"],
        "info_sufficiency": "sufficient", "needs_more_info": [], **changes,
    }


@pytest.mark.parametrize("changes", [
    {"p_up": 0.8}, {"market_direction": "down"}, {"market_direction": "unknown"},
    {"trading_action": "buy"}, {"info_sufficiency": "insufficient"},
])
def test_probability_contract_rejects_inconsistent_output(changes):
    with pytest.raises(ValidationError):
        pilot.ProbabilityDraftV3.model_validate(draft(**changes))


def test_pilot_uses_only_frozen_text_and_checks_quotes(monkeypatch):
    cutoff = "2025-06-11T23:59:59+08:00"
    sample = {
        "event_id": "e1", "publish_date": "2025-06-11", "window_start": "2025-06-12",
        "information_cutoff_at": cutoff, "text_sha256": "fixture", "text_truncated": False,
    }
    event = {
        "event_id": "e1", "stock_code": "600000", "publish_date": "2025-06-11",
        "publish_time_precision": "day", "timestamp_confidence": 0.5, "ingest_time": cutoff,
        "source": "cninfo", "source_url": "https://example.test/",
    }
    document = "公司预计年度营业收入同比增长。"
    monkeypatch.setattr(pilot, "load_announcement_input", lambda _: document)

    def analyze(_prompt, ctx, text, schema, post_validate):
        assert ctx.as_of.isoformat() == cutoff and text == document
        result = schema.model_validate(draft())
        assert post_validate(result) == []
        wrong = schema.model_validate(draft(evidence=[
            {"claim": "收入变化", "quote": "公司预计年度营业收入同比大幅下滑", "locator": "公告正文"},
        ]))
        assert post_validate(wrong)
        return result, SimpleNamespace(tokens_in=10, tokens_out=10, cost_usd=None, model_version=None)

    assert pilot.evaluate_one(SimpleNamespace(analyze=analyze), None, sample, event)["status"] == "passed"


def test_rejected_provider_response_keeps_raw_text():
    invalid = '  ```json\n{"p_up": 2}\n```  '
    adapter = DeepSeekAdapter(
        api_key="test", model_id="test", max_repairs=0,
        transport=httpx.MockTransport(lambda _: httpx.Response(
            200, json={"choices": [{"message": {"content": invalid}}]},
        )),
    )
    with pytest.raises(ModelOutputError) as error:
        adapter.analyze(load_prompt("event_probability", "v3"), None, "公告正文", pilot.ProbabilityDraftV3)
    assert error.value.raw_attempts == (invalid,)


def test_diagnoses_input_coverage_separately_from_missing_verbatim_text():
    given = "公司预计年度营业收入同比增长"
    omitted = "公司计划下年度扩大现有生产规模"
    altered = "公司计划下年度大幅收缩生产规模"
    raw = json.dumps({"evidence": [{"quote": quote} for quote in (given, omitted, altered)]})
    result = pilot.diagnose_rejected_quotes(raw, given, f"{given}。{omitted}。")
    assert [row["status"] for row in result] == [
        "in_model_input", "only_in_full_extracted_text", "not_in_extracted_text",
    ]


def test_segment_evidence_is_resolved_from_source_and_rejects_unknown_ids():
    reference = {"p2-t1-r3": pilot.Segment("p2-t1-r3", "第 2 页表 1 第 3 行", "预计采购\n扩大需求")}
    valid = pilot.ProbabilityDraftV4.model_validate(draft(evidence=[
        {"claim": "预计采购需求增加", "segment_id": "p2-t1-r3"},
    ]))
    assert pilot.audit_segment_ids(valid, reference) == []
    assert pilot.resolve_segment_citations(valid, reference) == [{
        "claim": "预计采购需求增加", "segment_id": "p2-t1-r3",
        "locator": "第 2 页表 1 第 3 行", "quote": "预计采购\n扩大需求",
    }]
    invalid = pilot.ProbabilityDraftV4.model_validate(draft(evidence=[
        {"claim": "引用不存在的行", "segment_id": "p2-t1-r4"},
        {"claim": "重复引用", "segment_id": "p2-t1-r4"},
    ]))
    assert len(pilot.audit_segment_ids(invalid, reference)) == 3
    with pytest.raises(ValidationError):
        pilot.ProbabilityDraftV4.model_validate(draft())


def test_table_fragments_keep_cell_and_row_boundaries():
    from scripts.announcement_segments import _page_segments

    table = SimpleNamespace(extract=lambda: [["名称", "原因"], ["甲", None, "采购\n需求增加"]])
    page = SimpleNamespace(find_tables=lambda: [table], filter=lambda _: SimpleNamespace(extract_text=lambda: "正文内容"))
    segments = list(_page_segments(page, 4))
    assert segments[2].id == "p4-t1-r2"
    assert segments[2].text == "甲\n采购\n需求增加"
    assert segments[2].display == "列1：甲 | 列3：采购\n需求增加"
