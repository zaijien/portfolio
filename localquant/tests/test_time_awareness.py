"""时间感知与 cutoff 语义测试（设计 W24–W27 / §5）。"""

from __future__ import annotations

from agents.news_agent import elapsed_since, information_cutoff


# ---------------------------------------------------------------------------
# information_cutoff = min(prediction_time, available_at)
# ---------------------------------------------------------------------------


def test_cutoff_minute_precision_uses_exact_time() -> None:
    assert information_cutoff(
        publish_date="2025-06-11", publish_time="2025-06-11T20:51:53+08:00",
        prediction_time="2026-11-20T00:00:00+08:00",
    ) == "2025-06-11T20:51:53+08:00"


def test_cutoff_day_precision_uses_end_of_day() -> None:
    assert information_cutoff(
        publish_date="2025-06-11", publish_time=None,
        prediction_time="2026-11-20T00:00:00+08:00",
    ) == "2025-06-11T23:59:59+08:00"


def test_cutoff_never_exceeds_prediction_time() -> None:
    """预测早于信息可得时刻 → 取预测时刻（不能用未来信息）。"""
    assert information_cutoff(
        publish_date="2025-06-11", publish_time="2025-06-11T20:00:00+08:00",
        prediction_time="2025-06-11T18:00:00+08:00",
    ) == "2025-06-11T18:00:00+08:00"


def test_cutoff_missing_everything() -> None:
    assert information_cutoff(publish_date=None, publish_time=None) is None


# ---------------------------------------------------------------------------
# elapsed_since：自然时间，不冒充交易时间
# ---------------------------------------------------------------------------


def test_elapsed_hours() -> None:
    iso, text, precision = elapsed_since(
        event_time=None, publish_time="2025-06-11T09:00:00+08:00",
        publish_date="2025-06-11", prediction_time="2025-06-11T12:00:00+08:00",
    )
    assert precision == "minute"
    assert iso.startswith("2025-06-11T09:00")
    assert "3 小时" in text


def test_elapsed_weekend_is_natural_time() -> None:
    """周六事件、周一预测：约 2 天自然时间（不是 2 个交易日）。"""
    _, text, _ = elapsed_since(
        event_time=None, publish_time="2025-06-07T10:00:00+08:00",
        publish_date="2025-06-07", prediction_time="2025-06-09T10:00:00+08:00",
    )
    assert "2 天" in text
    assert "交易日" not in text


def test_elapsed_days() -> None:
    _, text, _ = elapsed_since(
        event_time=None, publish_time="2025-06-01T10:00:00+08:00",
        publish_date="2025-06-01", prediction_time="2025-06-11T10:00:00+08:00",
    )
    assert "10 天" in text


def test_elapsed_falls_back_to_date_precision() -> None:
    """只有日期时不编造时刻，标注 day 精度。"""
    iso, text, precision = elapsed_since(
        event_time=None, publish_time=None, publish_date="2025-06-11",
        prediction_time="2025-06-13T12:00:00+08:00",
    )
    assert precision == "day"
    assert iso.startswith("2025-06-11T00:00")
    assert "天" in text


def test_elapsed_unknown_does_not_invent() -> None:
    iso, text, precision = elapsed_since(
        event_time=None, publish_time=None, publish_date=None,
        prediction_time="2025-06-13T12:00:00+08:00",
    )
    assert precision == "unknown"
    assert iso == "未知"
    assert "无法确定" in text


# ---------------------------------------------------------------------------
# prompt：时间感知变量真的进了模板
# ---------------------------------------------------------------------------


def test_timeaware_prompt_has_time_variables() -> None:
    from pathlib import Path

    text = Path("models/prompts/event_analysis.timeaware.md").read_text(encoding="utf-8")
    for placeholder in ("{event_time}", "{prediction_time}", "{elapsed_time}",
                        "{event_time_precision}", "{information_cutoff}"):
        assert placeholder in text


def test_v1_prompt_left_untouched() -> None:
    """旧 prompt 不改，保证历史 run 的 prompt_hash 仍可复现。"""
    from pathlib import Path

    text = Path("models/prompts/event_analysis.v1.md").read_text(encoding="utf-8")
    assert "{elapsed_time}" not in text


# ---------------------------------------------------------------------------
# time_context 与最终 prompt 使用同一份变量
# ---------------------------------------------------------------------------


def test_time_context_values_appear_in_rendered_prompt() -> None:
    """同一份 template_vars 既用于渲染、也用于记录，值必须一致。"""
    from datetime import datetime
    from agents.news_agent import _template_vars
    from agents.schemas import AnalysisContext
    from models.deepseek import load_prompt, parse_template, render_prompt

    ctx = AnalysisContext(
        event_id="e1", stock_code="300035", event_time=None,
        publish_date="2025-06-11", publish_time=None, publish_time_precision="day",
        timestamp_confidence=0.5,
        ingest_time=datetime.fromisoformat("2025-06-11T16:00:00+08:00"),
        as_of=datetime.fromisoformat("2025-06-13T12:00:00+08:00"),
        source="test", source_url="https://x",
    )
    event = {"event_id": "e1", "stock_code": "300035", "event_time": None,
             "publish_date": "2025-06-11", "publish_time": None,
             "event_type": "other"}

    variables = _template_vars(ctx, event)
    prompt = load_prompt("event_analysis", "timeaware")
    parts = parse_template(prompt.template)
    rendered = render_prompt(parts.user, {**variables, "document": "正文", "allowed_types": "a"})

    for key in ("event_time", "prediction_time", "elapsed_time",
                "event_time_precision", "information_cutoff"):
        assert variables[key] in rendered, f"{key} 未出现在最终 prompt 中"
