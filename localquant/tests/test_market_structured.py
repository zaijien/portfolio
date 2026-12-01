"""market_agent 结构化产出 + 程序可确定口径的测试。"""

from __future__ import annotations

from datetime import date

import pytest

from agents.contract import AgentReport, Evidence, Finding, PredictionClaim
from combo.basis import program_basis
from combo.claim import extract_claims
from combo.models import ComboTask
from combo.subject import SubjectResolution


class _StubResolver:
    def __call__(self, hint):
        if not hint:
            return SubjectResolution(None, "no_hint")
        return SubjectResolution(str(hint), "resolved", str(hint))
from combo.predicates import Vocabulary

AS_OF = "2025-06-30T15:00:00+08:00"


def _calendar() -> list[str]:
    # 2025 年 6 月最后两周的交易日（够 20d 窗口使用）
    return [
        "2025-05-30", "2025-06-03", "2025-06-04", "2025-06-05", "2025-06-06",
        "2025-06-09", "2025-06-10", "2025-06-11", "2025-06-12", "2025-06-13",
        "2025-06-16", "2025-06-17", "2025-06-18", "2025-06-19", "2025-06-20",
        "2025-06-23", "2025-06-24", "2025-06-25", "2025-06-26", "2025-06-27",
        "2025-06-30",
    ]


VOCAB = Vocabulary(
    version="v2",
    definitions={
        "price_return": "区间价格收益",
        "volatility": "区间年化波动率",
        "drawdown": "距区间高点的回撤",
        "market_regime": "市场状态",
    },
    relations={},
)


def _report() -> AgentReport:
    return AgentReport(
        task_id="t", agent_name="market", agent_version="v0", as_of=AS_OF,
        findings=[
            Finding(key="ret_20d", summary="20 日收益 2.90%", value=0.029,
                    structured={"subject_hint": "CN_INDEX_SSE_000001", "predicate": "price_return", "value": 0.029,
                                "unit": "ratio", "time_window": "20d",
                                "measurement_basis": "close_to_close",
                                "evidence_indexes": [0]}),
            Finding(key="volatility", summary="波动 8.7%", value=0.087,
                    structured={"subject_hint": "CN_INDEX_SSE_000001", "predicate": "volatility", "value": 0.087,
                                "unit": "ratio", "time_window": "20d",
                                "measurement_basis": "close_pct_change_annualized",
                                "evidence_indexes": [0]}),
        ],
        evidence=[Evidence(claim="收盘价", locator="idx", value=3400.0,
                           source_url="https://quote.eastmoney.com",
                           publish_date="2025-06-30", quote_locatable=True)],
        uncertainty=["u"],
        predictions=[PredictionClaim(subject="000001", metric="index_up_5d",
                                     horizon_days=5, direction="up", falsification=["x"])],
    )


def _task() -> ComboTask:
    return ComboTask(
        logical_task_id="lt", as_of=AS_OF, question="q",
        agents=["market"], required_capabilities=["market"],
        subject_instrument_id="CN_INDEX_SSE_000001", event_id=None,
    )


def test_program_basis_registry() -> None:
    assert program_basis("market", "price_return") == "close_to_close"
    assert program_basis("news", "price_return") is None
    assert program_basis(None, "price_return") is None


def test_market_claims_are_mapped_and_program_based() -> None:
    claims = extract_claims(_report(), run_id="r", task=_task(), vocab=VOCAB,
                            subtask_id="st", calendar=_calendar(),
                            calendar_version="test-v1", subject_resolver=_StubResolver())
    assert len(claims) == 2
    for claim in claims:
        assert claim.mapping_status == "mapped"
        assert claim.structure_check == "pass"
        assert claim.measurement_basis_source == "program_derived"
        assert claim.resolved_window is not None
        assert claim.comparison["metric_level"] is True
        assert claim.comparison["subject_level"] is True


def test_agent_declared_basis_is_overridden_by_program() -> None:
    """模型声明与程序可证口径不一致时，以程序为准并留痕。"""
    report = _report()
    # 必须走 model_validate：model_copy 会绕过 validation_alias，写不进 structured_raw
    bad = Finding.model_validate({
        "key": "ret_20d", "summary": "20 日收益 2.90%", "value": 0.029,
        "structured": {
            "predicate": "price_return", "value": 0.029, "unit": "ratio",
            "time_window": "20d", "measurement_basis": "open_to_close",
            "evidence_indexes": [0],
        },
    })
    report = report.model_copy(update={"findings": [bad] + report.findings[1:]})
    claim = extract_claims(report, run_id="r", task=_task(), vocab=VOCAB,
                           subtask_id="st", calendar=_calendar(),
                           subject_resolver=_StubResolver())[0]
    assert claim.measurement_basis == "close_to_close"
    assert "basis_overridden" in (claim.notes or "")


def test_news_declared_basis_stays_agent_asserted() -> None:
    """news 的口径程序无法证明，只能是 agent_asserted（因而不参与数值比较）。"""
    report = AgentReport(
        task_id="t", agent_name="news", agent_version="v0", as_of=AS_OF,
        findings=[Finding(key="x", summary="合同 10 亿", value=1.0e9,
                          structured={"predicate": "price_return", "value": 1.0e9,
                                      "unit": "CNY", "time_window": "20d",
                                      "measurement_basis": "公告口径",
                                      "evidence_indexes": [0]})],
        evidence=[Evidence(claim="公告", locator="p1", value=1.0e9, quote_locatable=True)],
        uncertainty=["u"],
        predictions=[PredictionClaim(subject="s", metric="m", horizon_days=5,
                                     direction="up", falsification=["x"])],
    )
    claim = extract_claims(report, run_id="r", task=_task(), vocab=VOCAB,
                           subtask_id="st", calendar=_calendar(),
                           subject_resolver=_StubResolver())[0]
    assert claim.measurement_basis_source == "agent_asserted"
    assert claim.comparison["metric_level"] is False
