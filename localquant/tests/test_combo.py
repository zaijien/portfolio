"""协作层测试：校验规则、关系检测、状态机、隔离、组合约束。

原则：用 fixture 构造 AgentReport，零模型调用、零网络。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime

import pytest

from agents.contract import AgentReport, Evidence, Finding, PredictionClaim
from combo.chain import validate_chains
from combo.claim import extract_claims, validate_claim
from combo.models import Claim, ComboTask, ComputationProvenance, EvidenceRef
from combo.predicates import Vocabulary
from combo.relations import classify_computation, detect_conflicts, detect_evidence_duplicates
from combo.runner import aggregate_status, run_combo
from combo.models import SubtaskResult

AS_OF = "2025-06-30T15:00:00+08:00"


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


def _prediction() -> PredictionClaim:
    return PredictionClaim(
        subject="CN_STOCK_SZSE_300035", metric="up_5d", horizon_days=5, direction="up",
        calibration="uncalibrated", falsification=["若 5 日收益≤0 则错误"],
    )


def make_report(
    agent: str,
    *,
    findings: list[Finding] | None = None,
    evidence: list[Evidence] | None = None,
    as_of: str = AS_OF,
    uncertainties: list[str] | None = None,
) -> AgentReport:
    return AgentReport(
        task_id=f"t-{agent}",
        agent_name=agent,
        agent_version="v0",
        agent_kind="analyst",
        as_of=as_of,
        findings=findings or [Finding(key="price_return", summary="收益", value=0.05)],
        evidence=evidence or [Evidence(claim="收益", locator="k1", value=0.05)],
        uncertainty=uncertainties or ["样本不足"],
        predictions=[_prediction()],
    )


def make_task(agents: list[str], *, required: list[str] | None = None,
              subject: str | None = None) -> ComboTask:
    return ComboTask(
        logical_task_id="lt-test", as_of=AS_OF, question="测试问题",
        agents=agents, required_capabilities=required if required is not None else agents,
        event_id=None, subject_instrument_id=subject,
    )


def test_combo_shares_inflight_market_request(conn, tmp_path, monkeypatch):
    import time

    import pandas as pd
    from quant import market

    monkeypatch.setattr(market, "CACHE_DIR", tmp_path)
    calls = []

    def fetch(*args, **kwargs):
        calls.append(kwargs)
        scope, _ = market._active_request_scope.get()
        deadline = time.monotonic() + 5
        while not scope.shared_requests and time.monotonic() < deadline:
            time.sleep(0.01)
        assert scope.shared_requests == 1
        return pd.DataFrame({
            "date": ["2025-06-27"], "open": [1], "high": [1], "low": [1], "close": [1],
        })

    def agent(name, task):
        frame = market.cached_daily(None, code="300035", beg="20250627", end="20250630")
        assert market.market_data_version(frame)
        return make_report(name)

    monkeypatch.setattr(market, "fetch_daily", fetch)
    result = run_combo(conn, make_task(["market", "quant"]), agent_runner=agent)
    assert len(calls) == 1
    assert all(subtask.report is not None for subtask in result.subtasks)
    note = conn.execute(
        "SELECT detail_json FROM combo_run_note WHERE run_id=? AND kind='market_request_reuse'",
        (result.run_id,),
    ).fetchone()
    assert json.loads(note["detail_json"]) == {"shared_requests": 1}


def _vocab(conn: sqlite3.Connection) -> Vocabulary:
    return Vocabulary.load(conn)


class _StubResolver:
    """测试用：任何非空 hint 都解析成固定标的。"""

    def __call__(self, hint):
        from combo.subject import SubjectResolution
        if not hint:
            return SubjectResolution(None, "no_hint")
        return SubjectResolution(str(hint), "resolved", str(hint))


def _extract(conn, report, task=None):
    task = task or make_task([report.agent_name])
    return extract_claims(report, run_id="run-x", task=task, vocab=_vocab(conn),
                          subtask_id="st-1", subject_resolver=_StubResolver())


# ---------------------------------------------------------------------------
# C1–C11 校验
# ---------------------------------------------------------------------------


def _claim(**over) -> Claim:
    base = dict(
        claim_id="c1", run_id="run-x", kind="analysis", produced_by="news",
        subject_id="CN_STOCK_SZSE_300035", predicate="price_return", text="t",
        evidence=(EvidenceRef(subtask_id="st-1", evidence_index=0),),
        mapping_status="mapped", conflict_eligible=True,
    )
    base.update(over)
    return Claim(**base)


def test_c1_orchestrator_cannot_assert_fact() -> None:
    problems = validate_claim(
        _claim(kind="fact", produced_by="orchestrator"), run_id="run-x", known_claim_ids={"c1"}
    )
    assert any("C1" in p for p in problems)


def test_c2_analysis_needs_evidence_or_parent() -> None:
    problems = validate_claim(
        _claim(evidence=(), parents=()), run_id="run-x", known_claim_ids={"c1"}
    )
    assert any("C2" in p for p in problems)


def test_c3_inference_needs_parents() -> None:
    problems = validate_claim(
        _claim(kind="inference", produced_by="orchestrator", evidence=(), parents=()),
        run_id="run-x", known_claim_ids={"c1"},
    )
    assert any("C3" in p for p in problems)


def test_c4_unknown_needs_reason() -> None:
    problems = validate_claim(
        _claim(kind="unknown", evidence=(), reason="  "), run_id="run-x", known_claim_ids={"c1"}
    )
    assert any("C4" in p for p in problems)


def test_c10_fact_needs_evidence() -> None:
    problems = validate_claim(
        _claim(kind="fact", evidence=()), run_id="run-x", known_claim_ids={"c1"}
    )
    assert any("C10" in p for p in problems)


def test_c11_unmapped_cannot_be_conflict_eligible() -> None:
    problems = validate_claim(
        _claim(mapping_status="unmapped", conflict_eligible=True),
        run_id="run-x", known_claim_ids={"c1"},
    )
    assert any("C11" in p for p in problems)


def test_claim_from_wrong_run_rejected() -> None:
    problems = validate_claim(_claim(run_id="other"), run_id="run-x", known_claim_ids={"c1"})
    assert any("不一致" in p for p in problems)


# ---------------------------------------------------------------------------
# 抽取：未映射不改变 kind
# ---------------------------------------------------------------------------


def test_unmapped_finding_keeps_fact_kind(conn: sqlite3.Connection) -> None:
    report = make_report("news", findings=[Finding(key="new_contract_disclosure",
                                                   summary="披露新合同", value=1.0)])
    claim = _extract(conn, report)[0]
    assert claim.kind == "fact"           # 有证据 + 数值 → fact，与词表无关
    assert claim.mapping_status == "unmapped"
    assert claim.conflict_eligible is False
    assert claim.predicate_original == "new_contract_disclosure"


def test_selected_finding_maps_to_predicate(conn: sqlite3.Connection) -> None:
    report = make_report("news", findings=[Finding(
        key="price_return", summary="涨 5%", value=0.05,
        structured={"subject_hint": "CN_STOCK_SZSE_300035", "predicate": "price_return",
                    "value": 0.05, "unit": "ratio", "evidence_indexes": [0]},
    )])
    claim = _extract(conn, report, make_task(["news"], subject="CN_STOCK_SZSE_300035"))[0]
    assert claim.mapping_status == "mapped"
    assert claim.predicate == "price_return"
    assert claim.conflict_eligible is True


def test_evidence_linkage_is_report_level(conn: sqlite3.Connection) -> None:
    report = make_report("news")
    claim = _extract(conn, report)[0]
    assert claim.evidence_linkage == "report_level"


# ---------------------------------------------------------------------------
# C5 / C6 / C12 引用链
# ---------------------------------------------------------------------------


def _leaf(cid: str) -> Claim:
    return _claim(claim_id=cid, kind="analysis", evidence=(EvidenceRef("st-1", 0),))


def test_c5_parent_must_exist() -> None:
    claims = [_claim(claim_id="i1", kind="inference", produced_by="orchestrator",
                     parents=("nope",), evidence=())]
    result = validate_chains(claims)
    assert any("C5" in p for p in result.problems.get("i1", []))


def test_c6_depth_limit() -> None:
    chain = [_leaf("a")]
    for i in range(1, 6):
        chain.append(_claim(claim_id=f"n{i}", kind="inference", produced_by="orchestrator",
                            parents=(f"n{i-1}" if i > 1 else "a",), evidence=()))
    result = validate_chains(chain)
    assert any("C6" in p and "深度" in p for p in result.problems.get("n5", []))


def test_c6_cycle_detected() -> None:
    claims = [
        _claim(claim_id="x", kind="inference", produced_by="orchestrator", parents=("y",), evidence=()),
        _claim(claim_id="y", kind="inference", produced_by="orchestrator", parents=("x",), evidence=()),
    ]
    result = validate_chains(claims)
    assert any("环" in p for problems in result.problems.values() for p in problems)


def test_c12_isolated_parent_blocks_chain() -> None:
    claims = [
        _claim(claim_id="a", isolated=True),
        _claim(claim_id="i1", kind="inference", produced_by="orchestrator", parents=("a",), evidence=()),
    ]
    result = validate_chains(claims)
    assert any("C12" in p for p in result.problems.get("i1", []))


def test_c12_indirect_illegal_evidence_blocked() -> None:
    """经合法的中间 claim 间接引用非法证据，也必须被拦。"""
    subtask = SubtaskResult(
        subtask_id="st-1", agent_name="news", capability="news",
        status="failed", outcome_kind="contract_violation", as_of=AS_OF,
    )
    claims = [
        _claim(claim_id="a", agent_name="news"),                     # 来自被拒报告
        _claim(claim_id="b", parents=("a",), agent_name="orchestrator", evidence=()),
        _claim(claim_id="i1", kind="inference", produced_by="orchestrator",
               parents=("b",), evidence=()),
    ]
    result = validate_chains(claims, subtask_by_agent={"news": subtask})
    assert any("C12" in p for p in result.problems.get("i1", []))


# ---------------------------------------------------------------------------
# 关系检测
# ---------------------------------------------------------------------------


def _c(cid, **over) -> Claim:
    base = dict(
        claim_id=cid, run_id="run-x", kind="analysis", produced_by="news",
        subject_id="CN_STOCK_SZSE_300035", predicate="revenue_impact", text="t",
        agent_name="news", mapping_status="mapped", conflict_eligible=True,
    )
    base.update(over)
    return Claim(**base)


def test_fact_conflict_requires_same_basis_and_window(conn) -> None:
    window = {"start": "2024-07-11", "end": "2024-07-17", "anchor": "2024-07-17T15:00:00+08:00", "calendar_id": "SSE", "calendar_version": "v1", "inclusive": "both"}
    a = _c("a", kind="fact", agent_name="news", value=1.0e9, unit="CNY",
           measurement_basis="公告口径", measurement_basis_source="program_derived",
           resolved_window=window)
    b = _c("b", kind="fact", agent_name="market", value=0.8e9, unit="CNY",
           measurement_basis="公告口径", measurement_basis_source="program_derived",
           resolved_window=window)
    rels = detect_conflicts([a, b], vocab=_vocab(conn))
    assert [r.kind for r in rels] == ["fact_conflict"]


def test_metric_conflict_when_basis_differs(conn) -> None:
    window = {"start": "2024-07-11", "end": "2024-07-17", "anchor": "2024-07-17T15:00:00+08:00", "calendar_id": "SSE", "calendar_version": "v1", "inclusive": "both"}
    a = _c("a", kind="fact", agent_name="market", value=0.18, unit="pct",
           measurement_basis="close_to_close", measurement_basis_source="program_derived",
           resolved_window=window)
    b = _c("b", kind="fact", agent_name="quant", value=0.12, unit="pct",
           measurement_basis="open_to_close", measurement_basis_source="program_derived",
           resolved_window=window)
    rels = detect_conflicts([a, b], vocab=_vocab(conn))
    assert [r.kind for r in rels] == ["metric_conflict"]
    assert rels[0].detail["comparable"] is False


def test_missing_basis_produces_no_conflict(conn) -> None:
    a = _c("a", kind="fact", agent_name="news", value=1.0)
    b = _c("b", kind="fact", agent_name="market", value=0.5)
    assert detect_conflicts([a, b], vocab=_vocab(conn)) == []


def test_analysis_conflict_on_opposite_polarity(conn) -> None:
    window = {"start": "2024-07-11", "end": "2024-07-17", "anchor": "2024-07-17T15:00:00+08:00", "calendar_id": "SSE", "calendar_version": "v1", "inclusive": "both"}
    a = _c("a", polarity="positive", resolved_window=window)
    b = _c("b", polarity="negative", agent_name="market", resolved_window=window)
    rels = detect_conflicts([a, b], vocab=_vocab(conn))
    assert [r.kind for r in rels] == ["analysis_conflict"]


def test_apparent_conflict_requires_layered_predicates(conn) -> None:
    a = _c("a", predicate="contract_amount")
    b = _c("b", predicate="revenue_impact", agent_name="market")
    rels = detect_conflicts([a, b], vocab=_vocab(conn))
    assert [r.kind for r in rels] == ["apparent_conflict"]


def test_apparent_conflict_suppressed_within_same_agent(conn) -> None:
    """同 Agent 内部的两条 finding 不构成跨 Agent 分歧，不报 apparent_conflict。"""
    a = _c("a", predicate="contract_amount")
    b = _c("b", predicate="revenue_impact")
    assert detect_conflicts([a, b], vocab=_vocab(conn)) == []


def test_unrelated_predicates_produce_nothing(conn) -> None:
    """predicate 不同且查表为 unrelated → 不产生任何关系。"""
    a = _c("a", predicate="price_return")
    b = _c("b", predicate="volume_ratio")
    assert detect_conflicts([a, b], vocab=_vocab(conn)) == []


def test_predicate_relation_is_symmetric(conn) -> None:
    vocab = _vocab(conn)
    assert vocab.relation_of("contract_amount", "revenue_impact") == "layered"
    assert vocab.relation_of("revenue_impact", "contract_amount") == "layered"


def test_unknown_predicate_relation_is_unknown(conn) -> None:
    assert _vocab(conn).relation_of("price_return", "not_registered") == "unknown"


# ---------------------------------------------------------------------------
# 证据重复：六种
# ---------------------------------------------------------------------------


def _comp(**over) -> ComputationProvenance:
    base = dict(
        metric_definition="close_to_close 5d", price_adjustment="unadjusted",
        data_time_range="2024-07-10..2024-07-17", input_source="em",
        implementation="quant.market.returns@v1", method_version="v1",
    )
    base.update(over)
    return ComputationProvenance(**base)


def test_identical_text_duplicate() -> None:
    a = _c("a", evidence=(EvidenceRef("st-1", 0, "text", source_url="u", quote_hash="h",
                                       evidence_id="ev1_t_same"),))
    b = _c("b", agent_name="market",
           evidence=(EvidenceRef("st-2", 0, "text", source_url="u", quote_hash="h",
                                 evidence_id="ev1_t_same"),))
    rels = detect_evidence_duplicates([a, b])
    assert rels[0].detail["duplicate_type"] == "identical_text"


def test_shared_source_duplicate() -> None:
    a = _c("a", evidence=(EvidenceRef("st-1", 0, "raw_data", data_key="kline:2024",
                                       evidence_id="ev1_r_same"),))
    b = _c("b", agent_name="market",
           evidence=(EvidenceRef("st-2", 0, "raw_data", data_key="kline:2024",
                                 evidence_id="ev1_r_same"),))
    rels = detect_evidence_duplicates([a, b])
    assert rels[0].detail["duplicate_type"] == "shared_source"


def test_shared_module_is_not_cross_validation() -> None:
    dtype, detail = classify_computation(_comp(), _comp())
    assert dtype == "shared_module"
    assert detail["cross_validation"] is False


def test_reproducible_computation_counts_as_cross_validation() -> None:
    dtype, detail = classify_computation(_comp(), _comp(implementation="other@v2"))
    assert dtype == "reproducible_computation"
    assert detail["cross_validation"] is True


def test_independent_computation_requires_different_sources() -> None:
    dtype, _ = classify_computation(_comp(), _comp(implementation="other@v2", input_source="tushare"))
    assert dtype == "independent_computation"


def test_incomparable_when_adjustment_differs() -> None:
    dtype, detail = classify_computation(_comp(), _comp(implementation="other@v2",
                                                       price_adjustment="qfq"))
    assert dtype == "incomparable_metric"
    assert detail["comparable"] is False


# ---------------------------------------------------------------------------
# 状态聚合（真值表）
# ---------------------------------------------------------------------------


def _st(agent, status, kind):
    return SubtaskResult(subtask_id=f"s-{agent}", agent_name=agent, capability=agent,
                         status=status, outcome_kind=kind, as_of=AS_OF)


@pytest.mark.parametrize(
    ("subtasks", "usable", "expected"),
    [
        ([_st("a", "completed", "ok"), _st("b", "completed", "ok")], 3, "completed"),
        ([_st("a", "completed", "ok"), _st("b", "completed", "ok")], 0, "failed"),
        ([_st("a", "partial", "incomplete_output"), _st("b", "partial", "incomplete_output")], 2, "partial"),
        ([_st("a", "completed", "ok"), _st("b", "partial", "incomplete_output")], 2, "partial"),
        ([_st("a", "completed", "ok"), _st("b", "failed", "failed_to_run")], 2, "partial"),
        ([_st("a", "partial", "incomplete_output"), _st("b", "failed", "failed_to_run")], 2, "partial"),
        ([_st("a", "failed", "failed_to_run"), _st("b", "failed", "failed_to_run")], 0, "failed"),
        ([_st("a", "running", None), _st("b", "completed", "ok")], 2, "running"),
        ([_st("a", "pending", None), _st("b", "completed", "ok")], 2, "running"),
        ([_st("a", "completed", "ok"), _st("b", "partial", "quarantined_as_of")], 2, "partial"),
        ([_st("a", "failed", "contract_violation"), _st("b", "completed", "ok")], 2, "partial"),
    ],
)
def test_status_truth_table(subtasks, usable, expected) -> None:
    status, _, _ = aggregate_status(
        subtasks, required_capabilities=[s.agent_name for s in subtasks], usable_claims=usable
    )
    assert status == expected


# ---------------------------------------------------------------------------
# 端到端：隔离、部分失败、报告级失败
# ---------------------------------------------------------------------------


def _runner(reports: dict[str, AgentReport | Exception]):
    def _run(name, task):
        outcome = reports[name]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    return _run


def test_quarantine_isolates_all_claims(conn: sqlite3.Connection) -> None:
    good = make_report("news")
    bad = make_report("market", as_of="2025-06-30T15:30:00+08:00")
    result = run_combo(conn, make_task(["news", "market"]),
                       agent_runner=_runner({"news": good, "market": bad}))
    assert result.status == "partial"
    assert result.quarantined_capabilities == ["market"]
    isolated = [c for c in result.claims if c.isolated]
    assert len(isolated) == len([c for c in result.claims if c.agent_name == "market"])
    assert any(r.kind == "as_of_mismatch" for r in result.relations)


def test_partial_failure_keeps_other_results(conn: sqlite3.Connection) -> None:
    good = make_report("news")
    result = run_combo(conn, make_task(["news", "market"]),
                       agent_runner=_runner({"news": good, "market": RuntimeError("boom")}))
    assert result.status == "partial"
    assert "market" in result.missing_capabilities
    assert [c for c in result.claims if c.agent_name == "news"]


def test_failed_agent_produces_no_claims(conn: sqlite3.Connection) -> None:
    result = run_combo(conn, make_task(["news", "market"]),
                       agent_runner=_runner({"news": make_report("news"),
                                             "market": RuntimeError("boom")}))
    assert not [c for c in result.claims if c.agent_name == "market"]


def test_rerun_creates_new_run_and_keeps_history(conn: sqlite3.Connection) -> None:
    task = make_task(["news"])
    first = run_combo(conn, task, agent_runner=_runner({"news": make_report("news")}))
    second = run_combo(conn, task, agent_runner=_runner({"news": make_report("news")}))
    assert first.run_id != second.run_id
    rows = conn.execute(
        "SELECT COUNT(*) FROM combo_run WHERE logical_task_id='lt-test'"
    ).fetchone()[0]
    assert rows == 2


def test_status_history_recorded(conn: sqlite3.Connection) -> None:
    result = run_combo(conn, make_task(["news"]),
                       agent_runner=_runner({"news": make_report("news")}))
    events = conn.execute(
        "SELECT from_status, to_status FROM combo_run_status_event WHERE run_id=? "
        "ORDER BY occurred_at, rowid", (result.run_id,)
    ).fetchall()
    assert events[0]["from_status"] is None and events[0]["to_status"] == "pending"
    assert events[-1]["to_status"] == result.status
    assert len(events) >= 3
