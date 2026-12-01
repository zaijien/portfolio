"""阶段四管道测试：全部离线，用 httpx.MockTransport 假造模型响应。

覆盖三类最容易被写错、且一旦写错就会静默出错的东西：
  1. 引文定位（幻觉防线）
  2. prompt 渲染（JSON 大括号 vs 占位符）
  3. 校验失败后的纠正重试与缓存
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

from agents.schemas import AnalysisContext, EventAnalysisDraft
from agents.news_agent import _template_vars, quote_locatable
from models.deepseek import DeepSeekAdapter, load_prompt, parse_template, render_prompt
from models.pricing import estimate_cost, is_peak
from store.timeutil import iso_ts, now


# ---------------------------------------------------------------------------
# 引文定位
# ---------------------------------------------------------------------------


DOCUMENT = "公司预计 2024 年半年度实现归属于上市公司股东的净利润\n11,593.31 万元至 13,525.53 万元，比上年同期增长：20%-40%。"


def test_quote_locatable_exact_match() -> None:
    assert quote_locatable("比上年同期增长：20%-40%", DOCUMENT)


def test_quote_locatable_tolerates_line_breaks() -> None:
    """PDF 抽取会在句中插换行，模型转写也会断行，两者都必须容忍。"""
    assert quote_locatable("归属于上市公司股东的净利润 11,593.31 万元", DOCUMENT)


def test_quote_locatable_rejects_paraphrase() -> None:
    assert not quote_locatable("净利润大幅增长四成左右", DOCUMENT)


def test_quote_locatable_rejects_too_short() -> None:
    assert not quote_locatable("净利润", DOCUMENT)


# ---------------------------------------------------------------------------
# prompt 渲染
# ---------------------------------------------------------------------------


def test_render_prompt_ignores_json_braces() -> None:
    """模板里含 JSON 示例，str.format 会把它当占位符而报 KeyError。"""
    template = '输出 {"direction": "up"}\n原文：{document}'
    rendered = render_prompt(template, {"document": "ABC"})
    assert '{"direction": "up"}' in rendered
    assert "原文：ABC" in rendered


def test_render_prompt_raises_on_missing_variable() -> None:
    with pytest.raises(KeyError, match="document"):
        render_prompt("原文：{document}", {})


def test_prompt_file_parses_into_system_and_user() -> None:
    prompt = load_prompt("event_analysis", "v1")
    parts = parse_template(prompt.template)
    assert "公告研究员" in parts.system
    assert "{document}" in parts.user
    assert prompt.template_hash  # 非空，可写入 run.prompt_hash


# ---------------------------------------------------------------------------
# 计价
# ---------------------------------------------------------------------------


def test_peak_windows_follow_utc_weekday_rules() -> None:
    # 2026-11-17 是周二
    assert is_peak(datetime(2026, 11, 17, 2, 0, tzinfo=timezone.utc)) is True    # 01-04
    assert is_peak(datetime(2026, 11, 17, 7, 0, tzinfo=timezone.utc)) is True    # 06-10
    assert is_peak(datetime(2026, 11, 17, 5, 0, tzinfo=timezone.utc)) is False   # 谷时
    assert is_peak(datetime(2026, 11, 17, 12, 0, tzinfo=timezone.utc)) is False  # 谷时
    assert is_peak(datetime(2026, 11, 21, 2, 0, tzinfo=timezone.utc)) is False   # 周六


PRICING = {
    "deepseek-flash": {
        "input_miss_peak": 0.30,
        "input_miss_offpeak": 0.15,
        "output_peak": 1.20,
        "output_offpeak": 0.60,
    }
}


def test_cost_uses_peak_and_offpeak_rates() -> None:
    peak = estimate_cost(PRICING, "deepseek-flash", 1_000_000, 1_000_000,
                         at=datetime(2026, 11, 17, 2, 0, tzinfo=timezone.utc))
    offpeak = estimate_cost(PRICING, "deepseek-flash", 1_000_000, 1_000_000,
                            at=datetime(2026, 11, 17, 12, 0, tzinfo=timezone.utc))
    assert peak == pytest.approx(1.50)
    assert offpeak == pytest.approx(0.75)


def test_unknown_model_returns_no_cost() -> None:
    """未配置单价必须是 None，不能返回 0——0 会伪装成「免费」。"""
    assert estimate_cost(PRICING, "some-other-model", 100, 100) is None


# ---------------------------------------------------------------------------
# 适配器：纠正重试、缓存、思考模式参数
# ---------------------------------------------------------------------------


VALID_DRAFT = {
    "event_type": "earnings_forecast",
    "direction": "up",
    "horizon_days": 5,
    "p_up": 0.7,
    "confidence": 0.6,
    "magnitude": "medium",
    "evidence": [
        {"claim": "同比增长 20%-40%", "quote": "比上年同期增长：20%-40%", "locator": "表格第 1 行"}
    ],
    "uncertainty": ["缺少去年同期基数"],
    "info_sufficiency": "sufficient",
    "needs_more_info": [],
}


def _ctx() -> AnalysisContext:
    return AnalysisContext(
        event_id="E1",
        stock_code="301305",
        publish_date="2024-07-17",
        publish_time=datetime.fromisoformat("2024-07-17T19:34:00+08:00"),
        publish_time_precision="minute",
        timestamp_confidence=0.9,
        ingest_time=datetime.fromisoformat("2024-07-17T19:40:00+08:00"),
        as_of=now(),
        source="cninfo",
        source_url="https://example.com/a.pdf",
    )


def _vars() -> dict[str, str]:
    """复用生产代码的模板变量，避免测试里自造一套而漏测真实路径。"""
    return _template_vars(_ctx(), {"event_type": "earnings_forecast"})


class ScriptedTransport:
    """按顺序返回预设响应，并记录请求体供断言。"""

    def __init__(self, replies: list[dict]) -> None:
        self.replies = list(replies)
        self.requests: list[dict] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(json.loads(request.content))
        if not self.replies:
            raise AssertionError("收到超出预期的请求")
        payload = self.replies.pop(0)
        return httpx.Response(200, json=payload)


def _reply(content: str) -> dict:
    return {
        "model": "deepseek-flash",
        "choices": [{"message": {"content": content}}],
        "usage": {
            "prompt_tokens": 1000,
            "completion_tokens": 200,
            "completion_tokens_details": {"reasoning_tokens": 120},
        },
    }


def _adapter(script: ScriptedTransport, cache_dir: Path | None = None, **kw) -> DeepSeekAdapter:
    return DeepSeekAdapter(
        api_key="test-key",
        model_id="deepseek-flash",
        transport=httpx.MockTransport(script.handler),
        pricing=PRICING,
        cache_dir=cache_dir,
        **kw,
    )


def test_news_analysis_freezes_market_snapshot_before_call_and_binds_run(conn, tmp_path, monkeypatch):
    from agents import news_agent
    from data_layer.pdf_text import ExtractedText
    from quant import market_snapshot
    from tests.conftest import insert_event

    insert_event(conn)
    order = []
    document = "比上年同期增长：20%-40%"
    monkeypatch.setattr(news_agent, "ROOT", tmp_path)
    monkeypatch.setattr(news_agent, "extract", lambda *args, **kwargs: ExtractedText(
        text=document, pages_total=1, pages_used=1, chars=len(document), truncated=False,
    ))
    monkeypatch.setattr(market_snapshot, "SNAPSHOT_DIR", tmp_path / "snapshots")

    def prepare(event, cutoff, *, kind):
        order.append("snapshot")
        assert cutoff == "2024-04-28T18:05:00+08:00"
        return {"event_id": event["event_id"], "kind": kind, "last_eligible_session": "2024-04-26",
                "used_in_prediction": False}

    monkeypatch.setattr(market_snapshot, "prepare_snapshot", prepare)
    wrapped = _adapter(ScriptedTransport([_reply(json.dumps(VALID_DRAFT, ensure_ascii=False))]))

    class RecordingAdapter:
        def analyze(self, prompt, ctx, text, schema, **options):
            order.append("model")
            assert text == document
            return wrapped.analyze(prompt, ctx, text, schema, **options)

    result = news_agent.analyze_event(
        conn, RecordingAdapter(), event_id="E0001", raw_path=tmp_path / "example.pdf",
        prompt=load_prompt("event_analysis", "v1"),
    )
    saved = market_snapshot.read_snapshot("E0001", f"news:{result.run_id}")
    assert order == ["snapshot", "model"]
    assert saved["kind"] == "recorded_at_analysis"
    assert saved["used_in_prediction"] is False
    assert saved["last_eligible_session"] == "2024-04-26"


def test_adapter_validates_and_records_tokens() -> None:
    script = ScriptedTransport([_reply(json.dumps(VALID_DRAFT, ensure_ascii=False))])
    prompt = load_prompt("event_analysis", "v1")
    draft, response = _adapter(script).analyze(prompt, _ctx(), DOCUMENT, EventAnalysisDraft,
                                               template_vars=_vars())
    assert draft.direction == "up"
    assert response.attempts == 1
    assert response.tokens_in == 1000
    assert response.tokens_out == 200
    assert response.reasoning_tokens == 120
    assert response.cost_usd is not None


def test_adapter_repairs_invalid_json() -> None:
    script = ScriptedTransport([
        _reply("这不是 JSON"),
        _reply(json.dumps(VALID_DRAFT, ensure_ascii=False)),
    ])
    prompt = load_prompt("event_analysis", "v1")
    _, response = _adapter(script).analyze(prompt, _ctx(), DOCUMENT, EventAnalysisDraft,
                                           template_vars=_vars())
    assert response.attempts == 2
    assert len(script.requests) == 2
    # 第二次请求必须带上纠正提示
    assert "合法 JSON" in json.dumps(script.requests[1], ensure_ascii=False)


def test_adapter_repairs_schema_violation() -> None:
    bad = dict(VALID_DRAFT, event_type="杜撰的类型")
    script = ScriptedTransport([
        _reply(json.dumps(bad, ensure_ascii=False)),
        _reply(json.dumps(VALID_DRAFT, ensure_ascii=False)),
    ])
    prompt = load_prompt("event_analysis", "v1")
    _, response = _adapter(script).analyze(prompt, _ctx(), DOCUMENT, EventAnalysisDraft,
                                           template_vars=_vars())
    assert response.attempts == 2


def test_adapter_repairs_failed_quote_locating() -> None:
    """引文定位失败必须打回重做，不能放行——这是幻觉防线。"""
    fake = dict(VALID_DRAFT)
    fake["evidence"] = [{"claim": "编的", "quote": "这段原文根本不存在", "locator": "第 9 页"}]
    script = ScriptedTransport([
        _reply(json.dumps(fake, ensure_ascii=False)),
        _reply(json.dumps(VALID_DRAFT, ensure_ascii=False)),
    ])
    prompt = load_prompt("event_analysis", "v1")

    def post_validate(draft: EventAnalysisDraft) -> list[str]:
        return [f"无法定位: {e.quote}" for e in draft.evidence if not quote_locatable(e.quote, DOCUMENT)]

    _, response = _adapter(script).analyze(
        prompt, _ctx(), DOCUMENT, EventAnalysisDraft,
        template_vars=_vars(), post_validate=post_validate,
    )
    assert response.attempts == 2


def test_adapter_uses_cache_on_second_call(tmp_path: Path) -> None:
    """缓存命中时不该再发请求，也不该再计费。"""
    script = ScriptedTransport([_reply(json.dumps(VALID_DRAFT, ensure_ascii=False))])
    prompt = load_prompt("event_analysis", "v1")
    adapter = _adapter(script, cache_dir=tmp_path)
    args = dict(template_vars=_vars())

    _, first = adapter.analyze(prompt, _ctx(), DOCUMENT, EventAnalysisDraft, **args)
    _, second = adapter.analyze(prompt, _ctx(), DOCUMENT, EventAnalysisDraft, **args)

    assert first.cache_hit is False
    assert second.cache_hit is True
    assert second.cost_usd is None  # 命中缓存不产生费用
    assert len(script.requests) == 1


def test_thinking_mode_switches_request_shape() -> None:
    prompt = load_prompt("event_analysis", "v1")
    args = dict(template_vars=_vars())

    script_on = ScriptedTransport([_reply(json.dumps(VALID_DRAFT, ensure_ascii=False))])
    _adapter(script_on, thinking="enabled", reasoning_effort="low").analyze(
        prompt, _ctx(), DOCUMENT, EventAnalysisDraft, **args
    )
    body_on = script_on.requests[0]
    assert body_on["thinking"] == {"type": "enabled"}
    assert body_on["reasoning_effort"] == "low"
    assert "temperature" not in body_on  # 思考模式下 temperature 会被忽略，不该假装生效

    script_off = ScriptedTransport([_reply(json.dumps(VALID_DRAFT, ensure_ascii=False))])
    _adapter(script_off, thinking="disabled").analyze(
        prompt, _ctx(), DOCUMENT, EventAnalysisDraft, **args
    )
    body_off = script_off.requests[0]
    assert body_off["thinking"] == {"type": "disabled"}
    assert body_off["temperature"] == 0.0


def test_draft_to_analysis_fills_source_and_locator_flags() -> None:
    """来源与时间由程序补，不让模型填——这是探针发现「00:00 冒充时刻」后的直接教训。"""
    ctx = _ctx()
    draft = EventAnalysisDraft.model_validate(VALID_DRAFT)
    analysis = draft.to_analysis(ctx, locatable=[True])
    ev = analysis.evidence[0]
    assert ev.source_url == ctx.source_url
    assert ev.publish_date == "2024-07-17"
    assert ev.publish_time == ctx.publish_time
    assert ev.quote_locatable is True
