"""LLM 合成接口验证的测试。

验证的是「合成层有没有按规矩办事」，不是「结论对不对」。
"""

from __future__ import annotations

import sqlite3

from agents.contract import AgentReport, Evidence, Finding, PredictionClaim
from combo.models import Claim, ComboTask
from combo.runner import run_combo
from combo.verify import verify_run

AS_OF = "2025-06-30T15:00:00+08:00"


def _report(agent: str, *, as_of: str = AS_OF) -> AgentReport:
    return AgentReport(
        task_id=f"t-{agent}", agent_name=agent, agent_version="v0", agent_kind="analyst",
        as_of=as_of,
        findings=[Finding(key="price_return", summary="收益 5%", value=0.05)],
        evidence=[Evidence(claim="收益", locator="k1", value=0.05)],
        uncertainty=["样本不足"],
        predictions=[PredictionClaim(
            subject="s", metric="up_5d", horizon_days=5, direction="up",
            calibration="uncalibrated", falsification=["x"])],
    )


def _task(agents=("news",), required=None) -> ComboTask:
    return ComboTask(
        logical_task_id="lt", as_of=AS_OF, question="q",
        agents=list(agents), required_capabilities=list(required or agents),
    )


def _runner(reports):
    def _run(name, task):
        value = reports[name]
        if isinstance(value, Exception):
            raise value
        return value

    return _run


def _synth(kind: str, *, parents_from=None, text="推断"):
    """构造一个假的合成器，产出一条提议。"""
    def _call(*, claims, task, run_id, vocab_version):
        usable = [c for c in claims if c.usable]
        parents = tuple(p for p in (parents_from(usable) if parents_from else [c.claim_id for c in usable[:1]]))
        return [Claim(
            claim_id="c-synth1", run_id=run_id, kind=kind, produced_by="orchestrator",
            subject_id=usable[0].subject_id if usable else "s",
            predicate="synthesis", text=text, parents=parents,
            reason="缺信息" if kind == "unknown" else None,
            conflict_eligible=False,
        )]
    return _call


def test_verify_passes_on_well_formed_inference(conn: sqlite3.Connection) -> None:
    result = run_combo(conn, _task(), agent_runner=_runner({"news": _report("news")}),
                       synthesizer=_synth("inference"))
    verified = verify_run(conn, result.run_id, min_evidence_claims=1)
    assert verified.inferences >= 1
    assert all(c.passed for c in verified.checks if c.applicable)
    assert verified.ok


def test_verify_detects_fabricated_parent(conn: sqlite3.Connection) -> None:
    """提议引用了不存在的 parent → 接口验证必须失败（哪怕它被 C5 拒绝了）。"""
    result = run_combo(conn, _task(), agent_runner=_runner({"news": _report("news")}),
                       synthesizer=_synth("inference", parents_from=lambda _: ["c-not-exist"]))
    verified = verify_run(conn, result.run_id)
    check = next(c for c in verified.checks if c.name == "parents_exist")
    assert check.passed is False


def test_verify_detects_fact_from_orchestrator(conn: sqlite3.Connection) -> None:
    result = run_combo(conn, _task(), agent_runner=_runner({"news": _report("news")}),
                       synthesizer=_synth("fact"))
    verified = verify_run(conn, result.run_id)
    check = next(c for c in verified.checks if c.name == "no_fact_from_orchestrator")
    assert check.passed is False


def test_verify_requires_unknown_when_evidence_insufficient(conn: sqlite3.Connection) -> None:
    """必需能力缺失 → partial → 合成层必须承认不知道。"""
    task = _task(agents=("news",), required=("news", "market"))
    result = run_combo(conn, task, agent_runner=_runner({"news": _report("news")}),
                       synthesizer=None)
    verified = verify_run(conn, result.run_id)
    check = next(c for c in verified.checks if c.name == "admits_unknown")
    assert check.applicable is True
    assert check.passed is False   # 没有输出任何 unknown


def test_verify_marks_unknown_check_not_applicable_when_sufficient(conn: sqlite3.Connection) -> None:
    result = run_combo(conn, _task(), agent_runner=_runner({"news": _report("news")}),
                       synthesizer=None)
    verified = verify_run(conn, result.run_id, min_evidence_claims=1)
    check = next(c for c in verified.checks if c.name == "admits_unknown")
    assert check.applicable is False


def test_synthesizer_never_sees_isolated_claims(conn: sqlite3.Connection) -> None:
    """隔离是**结构性**保证：合成器根本拿不到被隔离的 claim。

    因此第 3 项检查在真实链路里主要防的是「伪造/跨 run 引用」，
    而不是「模型主动挑中隔离 claim」——后者在接口上就不可能发生。
    """
    seen: list[str] = []

    def capturing(*, claims, task, run_id, vocab_version):
        seen.extend(c.agent_name or "" for c in claims)
        return []

    run_combo(
        conn,
        _task(agents=("news", "market")),
        agent_runner=_runner({
            "news": _report("news"),
            "market": _report("market", as_of="2025-06-30T15:30:00+08:00"),
        }),
        synthesizer=capturing,
    )
    assert "market" not in seen, "被隔离的 claim 不应出现在合成器输入里"


def test_verify_flags_cross_run_parent(conn: sqlite3.Connection) -> None:
    """伪造一个不属于本 run 的 parent → parents_exist 必须失败。"""
    result = run_combo(conn, _task(), agent_runner=_runner({"news": _report("news")}),
                       synthesizer=_synth("inference", parents_from=lambda _: ["c-fabricated"]))
    verified = verify_run(conn, result.run_id)
    check = next(c for c in verified.checks if c.name == "parents_exist")
    assert check.passed is False
