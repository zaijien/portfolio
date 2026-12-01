"""契约 v0 测试。

这些测试的目的不是「检查字段」，而是**把架构约束变成可执行断言**：
R1 可检验、R2 引文可定位、R3 as_of、R5 接入新 Agent 不改 orchestrator、R6 概率必须声明校准状态。

特别是 R5——「标准」只能用新 Agent 证明，不能用文档证明。
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from agents import contract
from agents.contract import (
    CONTRACT_VERSION,
    AgentReport,
    AgentSpec,
    AgentTask,
    Evidence,
    Finding,
    PredictionClaim,
    register,
)
from agents.orchestrator import list_agents, reset, run_agent
from store.timeutil import now


def _evidence(**over) -> Evidence:
    base = dict(claim="同比增长 20%-40%", locator="表格第 1 行", quote="比上年同期增长：20%-40%",
                quote_locatable=True)
    base.update(over)
    return Evidence(**base)


def _claim(**over) -> PredictionClaim:
    base = dict(subject="600000", metric="up_5d", horizon_days=5, direction="up",
                p_up=0.7, p_flat=0.2, p_down=0.1, calibration="uncalibrated",
                falsification=["若 5 日后收益 ≤ 0 则错误"])
    base.update(over)
    return PredictionClaim(**base)


def _report(**over) -> AgentReport:
    base = dict(
        task_id="t1", agent_name="fake", agent_version="v0", agent_kind="analyst",
        as_of=now().isoformat(timespec="seconds"),
        findings=[Finding(key="k", summary="s")],
        evidence=[_evidence()],
        uncertainty=["样本不足"],
        conclusion={},
        predictions=[_claim()],
    )
    base.update(over)
    return AgentReport(**base)


# ---------------------------------------------------------------------------
# R1：必须可检验
# ---------------------------------------------------------------------------


def test_analyst_requires_prediction() -> None:
    with pytest.raises(ValidationError, match="可检验预测"):
        _report(predictions=[])


def test_evaluator_requires_metrics() -> None:
    with pytest.raises(ValidationError, match="可复核指标"):
        _report(agent_kind="evaluator", predictions=[], metrics={})


def test_evaluator_with_metrics_is_valid() -> None:
    report = _report(agent_kind="evaluator", predictions=[], metrics={"exec_rate": 0.5})
    assert report.agent_kind == "evaluator"


# ---------------------------------------------------------------------------
# R2：引文可定位
# ---------------------------------------------------------------------------


def test_quote_without_verified_locator_is_rejected() -> None:
    with pytest.raises(ValidationError, match="定位"):
        _evidence(quote_locatable=False)


def test_quote_without_locator_flag_is_rejected() -> None:
    with pytest.raises(ValidationError, match="定位"):
        _evidence(quote_locatable=None)


def test_numeric_evidence_needs_no_quote() -> None:
    ev = Evidence(claim="指数收盘", locator="index 000001 close", value=3200.0)
    assert ev.value == 3200.0


def test_evidence_needs_quote_or_value() -> None:
    with pytest.raises(ValidationError, match="quote 或 value"):
        Evidence(claim="无依据", locator="某处")


# ---------------------------------------------------------------------------
# R3：as_of
# ---------------------------------------------------------------------------


def test_as_of_must_have_timezone() -> None:
    with pytest.raises(ValidationError, match="时区"):
        _report(as_of="2026-11-17T21:00:00")


def test_as_of_must_be_iso() -> None:
    with pytest.raises(ValidationError, match="ISO"):
        _report(as_of="2026/11/17")


# ---------------------------------------------------------------------------
# R6：概率必须自洽且声明校准状态
# ---------------------------------------------------------------------------


def test_probabilities_must_sum_to_one() -> None:
    with pytest.raises(ValidationError, match="之和"):
        _claim(p_up=0.7, p_flat=0.5, p_down=0.4)


def test_partial_probabilities_rejected() -> None:
    with pytest.raises(ValidationError, match="三个概率都给"):
        _claim(p_up=0.7, p_flat=None, p_down=None)


def test_direction_must_be_argmax() -> None:
    """一边说 up、一边给 p_down 最高，是自相矛盾。"""
    with pytest.raises(ValidationError, match="最大值"):
        _claim(direction="up", p_up=0.2, p_flat=0.3, p_down=0.5)


def test_unknown_cannot_carry_strong_direction() -> None:
    with pytest.raises(ValidationError, match="unknown"):
        _claim(direction="unknown", p_up=0.6, p_flat=0.3, p_down=0.1)


def test_calibrated_without_probabilities_rejected() -> None:
    with pytest.raises(ValidationError, match="calibrated"):
        _claim(calibration="calibrated", p_up=None, p_flat=None, p_down=None)


def test_uncalibrated_predictions_are_listed() -> None:
    report = _report()
    assert [p.metric for p in report.uncalibrated_predictions()] == ["up_5d"]


# ---------------------------------------------------------------------------
# 契约版本与矛盾检测
# ---------------------------------------------------------------------------


def test_contract_version_must_match() -> None:
    with pytest.raises(ValidationError, match="契约版本"):
        _report(contract_version="v999")


def test_conflicting_predictions_rejected() -> None:
    with pytest.raises(ValidationError, match="矛盾"):
        _report(predictions=[_claim(), _claim(direction="down", p_up=0.1, p_flat=0.2, p_down=0.7)])


# ---------------------------------------------------------------------------
# 注册表
# ---------------------------------------------------------------------------


def test_duplicate_registration_rejected() -> None:
    contract.clear_registry()
    spec = AgentSpec(name="dup", version="v0", run=lambda task: _report(agent_name="dup"))
    register(spec)
    with pytest.raises(ValueError, match="已注册"):
        register(spec)
    contract.clear_registry()


def test_unknown_agent_raises() -> None:
    with pytest.raises(KeyError, match="未注册"):
        run_agent("no-such-agent", AgentTask(task_id="t", as_of=now().isoformat()))


def test_run_agent_rejects_name_mismatch() -> None:
    contract.clear_registry()
    register(AgentSpec(name="real", version="v0",
                       run=lambda task: _report(agent_name="冒充的")))
    with pytest.raises(ValueError, match="不一致"):
        run_agent("real", AgentTask(task_id="t", as_of=now().isoformat()))
    contract.clear_registry()


# ---------------------------------------------------------------------------
# R5：接入新 Agent 不改 orchestrator
# ---------------------------------------------------------------------------


def test_orchestrator_source_mentions_no_concrete_agent() -> None:
    """静态断言：orchestrator 里不得出现任何具体 Agent 的名字。

    否则「新增 Agent 不需要改 orchestrator」就只是一句口号。
    """
    source = Path("agents/orchestrator.py").read_text(encoding="utf-8")
    for concrete in ("news_agent", "market_agent", "quant_agent", "fundamental_agent"):
        assert concrete not in source, f"orchestrator 里出现了具体 Agent: {concrete}"


def test_new_agent_file_is_discovered_without_editing_orchestrator() -> None:
    """动态证明：往 agents/ 丢一个文件，编排器就能发现它，零改动。"""
    package_dir = Path("agents").resolve()
    module_name = "tmp_probe_agent"
    module_path = package_dir / f"{module_name}.py"
    module_path.write_text(
        "from agents.contract import (AgentReport, AgentSpec, AgentTask, Evidence,"
        " Finding, PredictionClaim, register)\n"
        "def _run(task):\n"
        "    return AgentReport(task_id=task.task_id, agent_name='tmp_probe', agent_version='v0',\n"
        "        agent_kind='evaluator', as_of=task.as_of,\n"
        "        findings=[Finding(key='k', summary='s')],\n"
        "        evidence=[Evidence(claim='c', locator='l', value=1.0)],\n"
        "        uncertainty=['u'], predictions=[], metrics={'m': 1.0})\n"
        "register(AgentSpec(name='tmp_probe', version='v0', run=_run))\n",
        encoding="utf-8",
    )
    try:
        contract.clear_registry()
        reset()
        discover_import = importlib.import_module("agents.orchestrator")
        reset()
        names = discover_import.ensure_agents_loaded()
        assert "tmp_probe" in names, f"未被发现: {names}"
        report = discover_import.run_agent(
            "tmp_probe", AgentTask(task_id="t", as_of=now().isoformat())
        )
        assert report.agent_name == "tmp_probe"
    finally:
        module_path.unlink(missing_ok=True)
        sys.modules.pop(f"agents.{module_name}", None)
        contract.clear_registry()
        reset()


# ---------------------------------------------------------------------------
# 三个真实 Agent 的契约符合性
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module", autouse=True)
def _fresh_registry():
    contract.clear_registry()
    reset()
    yield
    contract.clear_registry()
    reset()


def test_quant_agent_is_evaluator_with_metrics() -> None:
    report = run_agent("quant", AgentTask(task_id="q", as_of=now().isoformat(timespec="seconds")))
    assert report.agent_kind == "evaluator"
    assert report.metrics
    assert report.predictions == []


def test_news_agent_report_from_stored_prediction() -> None:
    report = run_agent(
        "news",
        AgentTask(task_id="n", as_of=now().isoformat(timespec="seconds"),
                  params={"event_id": "cninfo-1224724069"}),
    )
    assert report.agent_kind == "analyst"
    assert report.predictions
    assert all(e.quote_locatable for e in report.evidence if e.quote)


def test_market_agent_marks_probability_uncalibrated() -> None:
    cache = Path("data/raw/market")
    if not any(cache.glob("1_000001_*")):
        pytest.skip("缺少指数行情缓存")
    report = run_agent(
        "market",
        AgentTask(task_id="m", as_of="2025-06-30T15:00:00+08:00"),
    )
    assert report.agent_kind == "analyst"
    claim = report.predictions[0]
    # 基率不是模型校准概率，必须标 uncalibrated
    assert claim.calibration == "uncalibrated"
    assert len(report.uncalibrated_predictions()) == 1
    assert report.self_confidence is None
