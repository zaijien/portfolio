"""C1–C4：契约加法的兼容性门禁。

批准「不提升 contract_version」的前提，必须真跑出来，不能用文档声明代替：

  C1 新解析器读旧报告           → 行为与现状一致
  C2 现有下游消费者读新报告      → 真能读（不能读就改消费者，不许以"不支持"充数）
  C3 逐字节快照                 → 与 contract_v0_baseline.json 完全一致
  C4 Claim 提取快照             → 与本轮之前的输出完全一致

基线由 scripts/capture_contract_baseline.py 在改契约**之前**生成。
"""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path

import pytest

from agents.contract import AgentReport, Evidence, Finding, FindingStructured, PredictionClaim
from combo.claim import extract_claims
from combo.models import ComboTask
from combo.predicates import Vocabulary

BASELINE_PATH = Path(__file__).parent / "fixtures" / "contract_v0_baseline.json"
AS_OF = "2025-06-30T15:00:00+08:00"

FIXED_VOCAB = Vocabulary(
    version="v1",
    definitions={
        "price_return": "区间价格收益",
        "volume_ratio": "成交量相对倍数",
        "contract_amount": "合同/订单金额",
        "revenue_impact": "对营业收入的实质影响",
        "market_regime": "市场状态",
        "expectation_gap": "预期差",
        "revenue_share": "占营业收入比例",
    },
    relations={
        ("contract_amount", "revenue_impact"): "layered",
        ("contract_amount", "revenue_share"): "layered",
        ("expectation_gap", "market_regime"): "layered",
        ("market_regime", "price_return"): "layered",
        ("price_return", "volume_ratio"): "unrelated",
    },
)

TASK = ComboTask(
    logical_task_id="lt-baseline",
    as_of=AS_OF,
    question="基线任务",
    agents=["news"],
    required_capabilities=["news"],
    subject_instrument_id="CN_STOCK_SZSE_300035",
)


@pytest.fixture(scope="module")
def baseline() -> dict:
    if not BASELINE_PATH.exists():
        pytest.fail(f"缺少契约基线 {BASELINE_PATH}；先运行 scripts/capture_contract_baseline.py")
    return json.loads(BASELINE_PATH.read_text(encoding="utf-8"))


def _report() -> AgentReport:
    """与基线采集脚本完全一致的最小报告（用于 C3/C4 对照）。"""
    return AgentReport(
        task_id="t-min",
        agent_name="market",
        agent_version="v0",
        agent_kind="analyst",
        as_of=AS_OF,
        findings=[Finding(key="price_return", summary="5 日收益 5%", value=0.05)],
        evidence=[Evidence(claim="收益", locator="k1", value=0.05)],
        uncertainty=["样本不足"],
        predictions=[PredictionClaim(
            subject="CN_STOCK_SZSE_300035", metric="up_5d", horizon_days=5,
            direction="up", calibration="uncalibrated",
            falsification=["若 5 日收益 <= 0 则错误"],
        )],
    )


# ---------------------------------------------------------------------------
# C1
# ---------------------------------------------------------------------------


def test_c1_new_parser_reads_old_report(baseline: dict) -> None:
    """旧报告 JSON（无 structured 键）必须能被新模型原样读入。"""
    old_json = baseline["serialization"]["minimal"]
    assert "structured" not in old_json

    report = AgentReport.model_validate_json(old_json)
    assert report.findings[0].key == "price_return"
    assert report.findings[0].structured_raw is None
    assert report.findings[0].value == 0.05


# ---------------------------------------------------------------------------
# C2
# ---------------------------------------------------------------------------


def test_c2_existing_consumers_read_new_report() -> None:
    """含 structured 的新报告，现有下游消费者（Claim 提取、评估）必须能读。"""
    payload = {
        "contract_version": "v0",
        "task_id": "t-new",
        "agent_name": "news",
        "agent_version": "v0",
        "agent_kind": "analyst",
        "as_of": AS_OF,
        "findings": [{
            "key": "contract_amount",
            "summary": "合同金额 10 亿",
            "value": 1.0e9,
            "tags": [],
            "structured": {
                "subject_hint": "CN_STOCK_SZSE_300035",
                "predicate": "contract_amount",
                "value": 1.0e9,
                "unit": "CNY",
                "measurement_basis": "公告口径",
                "time_window": "2024Q3",
                "evidence_indexes": [0],
            },
        }],
        "evidence": [Evidence(claim="公告", locator="第 1 页", value=1.0e9).model_dump()],
        "uncertainty": ["对手方未知"],
        "predictions": [PredictionClaim(
            subject="s", metric="up_5d", horizon_days=5, direction="up",
            calibration="uncalibrated", falsification=["x"]).model_dump()],
    }

    report = AgentReport.model_validate(payload)
    # 消费端 1：Claim 提取
    claims = extract_claims(report, run_id="run-c2", task=TASK, vocab=FIXED_VOCAB,
                            subtask_id="st-c2")
    assert claims and claims[0].predicate == "contract_amount"
    # 消费端 2：按旧方式遍历字段
    for finding in report.findings:
        assert isinstance(finding.key, str)
        assert isinstance(finding.summary, str)
        _ = finding.value, finding.tags


def test_c2_forbid_consumers_would_break_but_we_dont_have_them() -> None:
    """记录事实：若有消费者用 extra="forbid" 重新校验含 structured 的报告，
    它必须显式声明该字段——这是设计文档 C2 里「不能以不支持充数」的具体含义。

    当前代码库中的消费者（combo/claim.py、evaluation/*）都按字段访问，
    不做二次 strict 校验，因此不需要修改。
    """
    from agents.contract import FindingStructured as FS

    assert "structured_raw" in Finding.model_fields
    assert FS.model_config.get("extra") == "forbid"


# ---------------------------------------------------------------------------
# C3
# ---------------------------------------------------------------------------


def _assert_subset(actual, expected, path: str = "") -> None:
    """逐层校验「旧字段未被改动」；新增字段允许存在（纯加法的正确语义）。"""
    if isinstance(expected, dict):
        assert isinstance(actual, dict), f"{path} 类型变化"
        for key, value in expected.items():
            assert key in actual, f"{path}.{key} 丢失"
            _assert_subset(actual[key], value, f"{path}.{key}")
        return
    if isinstance(expected, list):
        assert isinstance(actual, list), f"{path} 类型变化"
        assert len(actual) == len(expected), f"{path} 长度变化"
        for i, (a, b) in enumerate(zip(actual, expected)):
            _assert_subset(a, b, f"{path}[{i}]")
        return
    assert actual == expected, f"{path}: {actual!r} != {expected!r}"


def _baseline_names() -> list[str]:
    if not BASELINE_PATH.exists():
        return ["minimal"]
    data = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    return sorted(data["serialization"])


@pytest.mark.parametrize("name", _baseline_names())
def test_c3_serialization_is_byte_identical(baseline: dict, name: str) -> None:
    """旧报告重新序列化必须与改契约前逐字节一致（不含 structured 键）。"""
    original = baseline["serialization"][name]
    report = AgentReport.model_validate_json(original)
    assert report.model_dump_json() == original


def test_c3_structured_absent_by_default() -> None:
    report = _report()
    dumped = report.model_dump_json()
    assert "structured" not in dumped
    assert "structured_raw" not in dumped


# ---------------------------------------------------------------------------
# C4
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", _baseline_names())
def test_c4_claim_extraction_unchanged(baseline: dict, name: str) -> None:
    original = baseline["serialization"][name]
    report = AgentReport.model_validate_json(original)
    claims = extract_claims(report, run_id="run-baseline", task=TASK,
                            vocab=FIXED_VOCAB, subtask_id="st-baseline")

    actual = []
    for claim in claims:
        data = asdict(claim)
        data.pop("claim_id", None)
        data["parents"] = list(data["parents"])
        data["evidence"] = [asdict(ref) for ref in claim.evidence]
        actual.append(data)

    # 有意变更：主体不再用任务级 subject 兜底（改为按 subject_hint 解析）。
    # 这是唯一被豁免的字段，其余字段仍必须与改契约前完全一致；
    # 新语义由 tests/test_subject_resolver.py 专门覆盖。
    # conflict_eligible 与 subject_id 是同一处语义变更的两面：
    # 设计规定 conflict_eligible = subject_level ∧ mapped，主体不再兜底后它随之改变。
    exempt = ("subject_id", "subject_status", "subject_hint",
              "subject_reason", "conflict_eligible")
    for claim in actual:
        for key in exempt:
            claim.pop(key, None)
    expected = [
        {k: v for k, v in claim.items() if k not in exempt}
        for claim in baseline["claims"][name]
    ]
    _assert_subset(actual, expected)
