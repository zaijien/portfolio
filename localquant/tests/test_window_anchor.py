"""时间窗锚点测试：新闻窗口从发布日起算，且不得引入未来信息。

审查要求（第一步）：
  1. 新闻窗口从公告发布时间起算
  2. 交易日窗口用交易日历计算，不按自然日加减
  3. publish_date 晚于 as_of 时不得纳入未来信息
  4. 发布时间缺失/无法解析时明确标记窗口不可用，不静默回退到 as_of
  5. 覆盖 as_of 与 publish_date 不相等的历史场景
"""

from __future__ import annotations

import pandas as pd

from agents.contract import AgentReport, Evidence, Finding, PredictionClaim
from agents.news_agent import to_report
from combo.claim import extract_claims
from combo.models import ComboTask
from combo.timewindow import resolve_window
from tests.window_fixtures import coverage_for

CAL = [
    "2025-06-04", "2025-06-05", "2025-06-06", "2025-06-09", "2025-06-10",
    "2025-06-11", "2025-06-12", "2025-06-13", "2025-06-16", "2025-06-17",
    "2025-06-18", "2025-06-19", "2025-06-20",
]

COV = coverage_for(CAL)
PUBLISH = "2025-06-11T00:00:00+08:00"
AS_OF = "2025-06-30T15:00:00+08:00"


# ---------------------------------------------------------------------------
# 窗口语义
# ---------------------------------------------------------------------------


def test_backward_window_unchanged() -> None:
    window, notes = resolve_window("5d", as_of=PUBLISH, calendar=CAL)
    assert window is not None
    # 含锚点日的 5 个交易日：06-05/06/09/10/11
    assert window.start == "2025-06-05" and window.end == "2025-06-11"
    assert notes == ()


def test_forward_window_from_anchor() -> None:
    """+5d = 锚点之后（严格晚于）5 个交易日，跨周末不按自然日累加。"""
    window, notes = resolve_window("+5d", as_of=AS_OF, calendar=CAL, anchor=PUBLISH, coverage=COV)
    assert window is not None
    assert window.start == "2025-06-12"   # 事件当日不计入
    assert window.end == "2025-06-18"     # 12/13/16/17/18，跳过 14-15 周末
    assert window.anchor.startswith("2025-06-11")
    assert notes == ()


def test_forward_window_anchor_after_as_of_is_rejected() -> None:
    """公告在 as_of 之后发布 → 引入未来信息，窗口判不可用。"""
    window, notes = resolve_window(
        "+5d", as_of="2025-06-10T15:00:00+08:00", calendar=CAL, anchor=PUBLISH, coverage=COV
    )
    assert window is None
    assert notes == ("anchor_after_as_of",)


def test_forward_window_unparsable_anchor() -> None:
    window, notes = resolve_window("+5d", as_of=AS_OF, calendar=CAL, anchor="not-a-date", coverage=COV)
    assert window is None
    assert notes == ("anchor_unresolved",)


def test_forward_window_insufficient_future_days() -> None:
    """锚点之后日历不足 N 天 → partial：起点可靠、终点留空，不缩水也不编造。"""
    window, notes = resolve_window(
        "+20d", as_of=AS_OF, calendar=CAL, anchor="2025-06-16", coverage=COV
    )
    assert window is not None
    assert window.start == "2025-06-17"
    assert window.end == ""              # 未知终点
    assert notes == ("insufficient_future_days",)


def test_forward_anchor_on_non_trading_day_shifted_forward() -> None:
    """周六锚点：保留真实日期，窗口从下一个交易日开始（不是「调整锚点」）。"""
    window, notes = resolve_window(
        "+2d", as_of=AS_OF, calendar=CAL, anchor="2025-06-14T00:00:00+08:00", coverage=COV
    )
    assert window is not None
    assert window.start == "2025-06-16"
    assert window.end == "2025-06-17"
    assert notes == ()


def test_backward_anchor_on_non_trading_day_falls_back() -> None:
    window, notes = resolve_window(
        "2d", as_of=AS_OF, calendar=CAL, anchor="2025-06-14T00:00:00+08:00", coverage=COV
    )
    assert window is not None
    assert window.end == "2025-06-13"
    assert "anchor_adjusted" in notes


# ---------------------------------------------------------------------------
# 端到端：as_of 与 publish_date 不相等
# ---------------------------------------------------------------------------


class _FakeRow(dict):
    pass


def _news_report(*, publish_date: str | None, as_of: str = AS_OF) -> AgentReport:
    """模拟 news_agent.to_report 的产出（不读库）。"""
    structured = {
        "subject_hint": "300035",
        "predicate": "market_direction",
        "unit": "none",
        "measurement_basis": "事件驱动方向判断",
        "evidence_indexes": [0],
    }
    if publish_date:
        structured["time_window"] = "+5d"
        structured["window_anchor"] = publish_date

    return AgentReport(
        task_id="t", agent_name="news", agent_version="v0", as_of=as_of,
        findings=[Finding(key="market_direction", summary="down", value="down",
                          tags=["negative"], structured=structured)],
        evidence=[Evidence(claim="公告", locator="p1", quote="公告内容摘要",
                           source_url="https://example.com/a", quote_locatable=True)],
        uncertainty=["u"],
        predictions=[PredictionClaim(subject="300035", metric="m", horizon_days=5,
                                     direction="down", falsification=["x"])],
    )


def _task(as_of: str) -> ComboTask:
    return ComboTask(logical_task_id="lt", as_of=as_of, question="q",
                     agents=["news"], required_capabilities=["news"])


def test_news_window_starts_at_publish_not_as_of(conn) -> None:
    """as_of 远晚于发布日时，窗口仍从发布日起算。"""
    report = _news_report(publish_date="2025-06-11T00:00:00+08:00")
    claim = extract_claims(report, run_id="r", task=_task(AS_OF), vocab=_vocab(),
                           subtask_id="st", calendar=CAL, calendar_version="test", coverage=COV)[0]
    assert claim.resolved_window is not None
    assert claim.resolved_window["start"] == "2025-06-12"
    assert claim.resolved_window["end"] == "2025-06-18"
    assert claim.resolved_window["anchor"].startswith("2025-06-11")


def test_news_window_rejected_when_publish_after_as_of(conn) -> None:
    report = _news_report(publish_date="2025-06-11T00:00:00+08:00")
    claim = extract_claims(report, run_id="r",
                           task=_task("2025-06-10T15:00:00+08:00"), vocab=_vocab(),
                           subtask_id="st", calendar=CAL, calendar_version="test", coverage=COV)[0]
    assert claim.resolved_window is None
    assert "anchor_after_as_of" in (claim.notes or "")
    assert claim.comparison["metric_level"] is False


def test_news_without_publish_date_has_no_window(conn) -> None:
    report = _news_report(publish_date=None)
    claim = extract_claims(report, run_id="r", task=_task(AS_OF), vocab=_vocab(),
                           subtask_id="st", calendar=CAL, calendar_version="test", coverage=COV)[0]
    assert claim.resolved_window is None
    assert claim.comparison["metric_level"] is False


def test_news_to_report_includes_anchor_from_db(conn, monkeypatch) -> None:
    """真实 to_report：publish_date 进入 window_anchor，窗口为前向。"""
    conn.execute(
        "INSERT INTO event (event_id, stock_code, event_type, publish_date, "
        "publish_time_precision, timestamp_confidence, ingest_time, source, source_url, "
        "raw_path, raw_sha256, content_hash, created_at) VALUES "
        "('e1','300035','other','2025-06-11','day',0.5,'2025-06-11T16:00:00+08:00',"
        "'test','https://x','data/x.pdf', ?, ?, '2025-06-11T16:00:00+08:00')",
        ("0" * 64, "0" * 64),
    )
    from store import repo
    from store.timeutil import parse_ts

    monkeypatch.setattr(repo, "now", lambda: parse_ts("2025-06-11T16:00:00+08:00"))

    run_id = repo.insert_run(
        conn, agent="news_agent", model="m", model_version=None, prompt_id="p",
        prompt_hash="0" * 64, data_version="dv", as_of="2025-06-11T16:00:00+08:00",
        input_ref="e1", params={}, tokens_in=None, tokens_out=None, cost_usd=None,
        cache_hit=False, latency_ms=0, status="success",
    )
    repo.insert_prediction(
        conn, run_id=run_id, event_id="e1", as_of="2025-06-11T16:00:00+08:00",
        direction="down", horizon_days=5, p_up=0.2, confidence=0.6,
        evidence=[
            {"claim": "公告", "locator": "公告标题", "quote": "关于年度报告监管问询函的回复公告",
             "quote_locatable": True},
            {"claim": "模型推断", "locator": "报告第 2 页", "quote": "归母净利润亏损5,231.70万元",
             "quote_locatable": True},
        ],
        uncertainty=[], data_version="dv", market_direction="down",
        analysis_version="v2",
    )
    conn.commit()

    report = to_report(conn, "e1", as_of=AS_OF)
    structured = report.findings[1].structured_raw
    assert structured["window_anchor"] == "2025-06-11"
    assert structured["time_window"] == "+5d"
    assert report.conclusion["document_kind"] == "监管问询函回复公告"
    assert "历史走势判断" in report.findings[1].summary
    assert report.findings[3].structured_raw["evidence_indexes"] == [1]
    assert "归母净利润亏损5,231.70万元" in report.findings[3].summary
    assert "模型推断" not in report.findings[3].summary


def _vocab():
    from combo.predicates import Vocabulary

    return Vocabulary(version="v1", definitions={"market_direction": "方向"}, relations={})
