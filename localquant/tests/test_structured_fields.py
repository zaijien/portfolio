"""结构化字段专项测试（设计 T1–T53 的核心集合）。

覆盖：两阶段解析、严格类型、降级、身份计算、时间窗、能力位、关系条件。
"""

from __future__ import annotations

import math

import pytest

from agents.contract import AgentReport, Evidence, Finding, FindingStructured, PredictionClaim
from combo.finding import dedupe_indexes, parse_structure
from combo.identity import (
    IdentityError,
    binding_id,
    canonical_params,
    computed_evidence_id,
    normalize_v1,
    quote_hash,
    raw_data_evidence_id,
    text_evidence_id,
)
from combo.predicates import Vocabulary
from combo.relations import (
    EPS_ABS,
    detect_conflicts,
    detect_evidence_duplicates,
    metric_comparable,
    same_subject,
    values_equal,
)
from combo.timewindow import (
    CALENDAR_MISMATCH,
    DISJOINT,
    EXACT_MATCH,
    UNAVAILABLE,
    WINDOW_OVERLAP,
    resolve_window,
    window_match,
)
from combo.models import Claim, EvidenceRef

AS_OF = "2024-07-17T15:00:00+08:00"

CAL = [
    "2024-07-08", "2024-07-09", "2024-07-10", "2024-07-11", "2024-07-12",
    "2024-07-15", "2024-07-16", "2024-07-17", "2024-07-18",
]

VOCAB = Vocabulary(
    version="v1",
    definitions={"contract_amount": "合同金额", "revenue_impact": "收入影响",
                 "price_return": "收益", "volume_ratio": "量比"},
    relations={("contract_amount", "revenue_impact"): "layered"},
)


# ---------------------------------------------------------------------------
# 两阶段解析：A 类 / B 类
# ---------------------------------------------------------------------------


def test_absent_structured_is_not_error() -> None:
    result = parse_structure(Finding(key="k", summary="s"))
    assert result.structure_check == "absent"


@pytest.mark.parametrize("raw", ["not-a-dict", [1, 2], 42])
def test_a_class_non_object(raw) -> None:
    """T40：字符串/数组/数字 → 阶段二 A 类，但 Finding 仍在。"""
    finding = Finding(key="k", summary="s", structured=raw)
    result = parse_structure(finding)
    assert result.structure_check == "failed:not_object"
    assert finding.key == "k"          # Finding 未被破坏


def test_a_class_unknown_field() -> None:
    """T36：未知字段 → 整块拒绝。"""
    finding = Finding(key="k", summary="s",
                      structured={"predicate": "contract_amount", "bogus": 1})
    assert parse_structure(finding).structure_check == "failed:unknown_fields"


@pytest.mark.parametrize("payload", [
    {"value": "15.0"},
    {"evidence_indexes": ["1", "2"]},
    {"evidence_indexes": [True]},
    {"value": 1.0, "unit": 5},
])
def test_a_class_strict_types(payload) -> None:
    """T53：严格类型，禁止隐式转换。"""
    finding = Finding(key="k", summary="s", structured=payload)
    assert parse_structure(finding).structure_check.startswith("failed:")


def test_b_class_invalid_unit_keeps_other_fields() -> None:
    """T8/T35：unit 非法只丢 unit+value，其余保留。"""
    finding = Finding(key="k", summary="s", structured={
        "predicate": "contract_amount", "value": 15.0, "unit": "percentage",
        "measurement_basis": "公告口径",
    })
    result = parse_structure(finding)
    assert result.structure_check == "pass"
    assert result.unit is None and result.value is None
    assert result.predicate == "contract_amount"
    assert result.measurement_basis == "公告口径"
    assert "unit" in result.degraded_fields


def test_b_class_non_finite_value() -> None:
    """T52：NaN 只丢 value。"""
    finding = Finding(key="k", summary="s", structured={
        "predicate": "price_return", "value": float("nan"), "unit": "pct",
    })
    result = parse_structure(finding)
    assert result.value is None
    assert result.unit == "pct"
    assert result.structure_check == "pass"


def test_b_class_magnitude_suspicious() -> None:
    """T51 前置：量级不符 → 标记 suspicious，不丢字段。"""
    finding = Finding(key="k", summary="s", structured={
        "predicate": "price_return", "value": 99999.0, "unit": "pct",
    })
    result = parse_structure(finding)
    assert result.value_unit_suspicious is True
    assert result.value == 99999.0


def test_index_dedupe_and_range() -> None:
    """T24/T3/T5：重复去重；越界与负数丢弃。"""
    kept, notes = dedupe_indexes((1, 1, 5, -1, 0), size=3)
    assert kept == (1, 0)
    assert any("duplicate_index_removed" in n for n in notes)
    assert any("index_out_of_range" in n for n in notes)


# ---------------------------------------------------------------------------
# 身份计算
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("raw", "expected"), [
    ("  营收  增长 15%  ", "营收 增长 15%"),
    ("营收\u3000增长", "营收 增长"),
    ("营收\r\n增长", "营收 增长"),
])
def test_normalize_vectors(raw, expected) -> None:
    """T28：固定测试向量。"""
    assert normalize_v1(raw) == expected


def test_normalize_keeps_case_and_punctuation() -> None:
    assert normalize_v1("A股，增长15%") == "A股，增长15%"


def test_canonical_params_is_order_independent() -> None:
    assert canonical_params({"b": 1.0, "a": 2}) == canonical_params({"a": 2, "b": 1})
    assert "1" in canonical_params({"a": 1}) and "1.0" not in canonical_params({"a": 1})


def test_canonical_params_rejects_non_finite() -> None:
    """T44。"""
    with pytest.raises(IdentityError):
        canonical_params({"x": math.inf})


def test_text_evidence_id_stable_across_order() -> None:
    """T16/T22：同引文两次解析同 ID；与 subtask 无关。"""
    a = text_evidence_id(source_url="u", quote="合同金额 10 亿元", locator="p1")
    b = text_evidence_id(source_url="u", quote="合同金额  10 亿元 ", locator="p1")
    assert a == b
    assert a.startswith("ev1_t_") and len(a) == len("ev1_t_") + 64


def test_raw_and_computed_ids() -> None:
    """T20/T21：raw_data 与 computed 各有稳定身份；computed 不含结果数值。"""
    raw = raw_data_evidence_id(dataset="kline", data_version="2024", record_key="000001")
    assert raw.startswith("ev1_r_")

    inputs = ["ev1_t_aaa", "ev1_t_bbb"]
    c1 = computed_evidence_id(method_version="v1", params={"n": 5}, input_evidence_ids=inputs)
    c2 = computed_evidence_id(method_version="v1", params={"n": 5},
                              input_evidence_ids=list(reversed(inputs)))
    assert c1 == c2 and c1.startswith("ev1_c_")

    c3 = computed_evidence_id(method_version="v2", params={"n": 5}, input_evidence_ids=inputs)
    assert c3 != c1


def test_binding_id_depends_on_subtask() -> None:
    a = binding_id(subtask_id="st-1", claim_id="c1", evidence_id="ev1_t_x", index_at_binding=0)
    b = binding_id(subtask_id="st-2", claim_id="c1", evidence_id="ev1_t_x", index_at_binding=0)
    assert a != b and a.startswith("ev1_b_")


def test_quote_hash_matches_normalization() -> None:
    assert quote_hash("  营收 增长  ") == quote_hash("营收 增长")


# ---------------------------------------------------------------------------
# 时间窗
# ---------------------------------------------------------------------------


def test_relative_window_anchor_and_inclusive() -> None:
    """T23：5d 含锚点日，按历史 as_of 解析。"""
    window, notes = resolve_window("5d", as_of=AS_OF, calendar=CAL, calendar_version="2026.11")
    assert window is not None
    assert window.start == "2024-07-11" and window.end == "2024-07-17"
    assert window.calendar_version == "2026.11"
    assert notes == ()


def test_relative_window_non_trading_day_falls_back() -> None:
    """T38：非交易日锚点回退并记 anchor_adjusted。"""
    window, notes = resolve_window("2d", as_of="2024-07-13T15:00:00+08:00", calendar=CAL)
    assert window is not None
    assert window.end == "2024-07-12"
    assert "anchor_adjusted" in notes


def test_relative_window_requires_timezone() -> None:
    with pytest.raises(Exception):
        resolve_window("5d", as_of="2024-07-17T15:00:00", calendar=CAL)


def test_window_mismatch_vs_unresolved() -> None:
    """T49：两种不可比必须分开——重叠判 overlap，缺失判 unavailable。"""
    w1, _ = resolve_window("5d", as_of=AS_OF, calendar=CAL)
    w2, _ = resolve_window("3d", as_of=AS_OF, calendar=CAL)
    # 3 日窗口完全落在 5 日窗口内 → 重叠，而不是「不同」
    assert window_match(w1, w2) == WINDOW_OVERLAP
    assert window_match(w1, None) == UNAVAILABLE


# ---------------------------------------------------------------------------
# 关系条件
# ---------------------------------------------------------------------------


def _claim(cid: str, **over) -> Claim:
    base = dict(
        claim_id=cid, run_id="r", kind="fact", produced_by="news", agent_name="news",
        subject_id="S1", predicate="price_return", text="t", value=1.0, unit="pct",
        measurement_basis="close_to_close", measurement_basis_source="program_derived",
        resolved_window={"start": "2024-07-11", "end": "2024-07-17"},
        mapping_status="mapped", conflict_eligible=True,
    )
    base.update(over)
    return Claim(**base)


def test_value_equality_tolerance() -> None:
    """T48：15 与 15.0000000001 视为相等。"""
    assert values_equal(15.0, 15.0000000001)
    assert not values_equal(15.0, 15.1)


def test_same_subject_requires_equal_ids() -> None:
    """T32：都有主体但不同主体 → 不产生冲突。"""
    a = _claim("a", subject_id="PA")
    b = _claim("b", agent_name="market", subject_id="CMB")
    assert same_subject(a, b) is False
    assert detect_conflicts([a, b], vocab=VOCAB) == []


def test_metric_comparable_requires_trusted_basis() -> None:
    """T25：agent_asserted 口径不具可比资格。"""
    a = _claim("a", measurement_basis_source="agent_asserted")
    b = _claim("b", agent_name="market")
    ok, reason = metric_comparable(a, b, VOCAB)
    assert ok is False and reason == "basis_low_confidence"


def test_metric_comparable_requires_same_unit() -> None:
    """T27：跨单位不可比（V1 不支持换算）。"""
    a = _claim("a", unit="pct")
    b = _claim("b", agent_name="market", unit="ratio")
    assert metric_comparable(a, b, VOCAB)[1] == "unit_mismatch"


def test_fact_conflict_only_when_comparable() -> None:
    a = _claim("a", value=10.0)
    b = _claim("b", agent_name="market", value=8.0)
    kinds = [r.kind for r in detect_conflicts([a, b], vocab=VOCAB)]
    assert kinds == ["fact_conflict"]

    b2 = _claim("b", agent_name="market", value=8.0, measurement_basis="open_to_close")
    kinds2 = [r.kind for r in detect_conflicts([_claim("a", value=10.0), b2], vocab=VOCAB)]
    assert "fact_conflict" not in kinds2


def test_analysis_conflict_requires_window_match() -> None:
    """T43：窗口不同 → 不判方向冲突。"""
    w2 = {"start": "2024-07-15", "end": "2024-07-17"}
    a = _claim("a", kind="analysis", polarity="positive", value=None)
    b = _claim("b", kind="analysis", agent_name="market", polarity="negative",
               value=None, resolved_window=w2)
    # 窗口 5d vs 3d 是重叠而非相同 → 非 exact_match，不判冲突
    assert window_match(a.resolved_window, b.resolved_window) == WINDOW_OVERLAP
    assert [r.kind for r in detect_conflicts([a, b], vocab=VOCAB)] == []


def test_evidence_duplicate_requires_non_null_ids() -> None:
    """T41：两个都未绑定 → 不是重复。"""
    a = _claim("a", evidence=(EvidenceRef("st-1", 0, "text"),))
    b = _claim("b", agent_name="market", evidence=(EvidenceRef("st-2", 0, "text"),))
    assert detect_evidence_duplicates([a, b]) == []


def test_evidence_duplicate_cross_agent_same_id() -> None:
    """T30：同一原文即使被不同 Agent 引用，也是同一条证据。"""
    a = _claim("a", evidence=(EvidenceRef("st-1", 0, "text", evidence_id="ev1_t_x"),))
    b = _claim("b", agent_name="market",
               evidence=(EvidenceRef("st-2", 0, "text", evidence_id="ev1_t_x"),))
    rels = detect_evidence_duplicates([a, b])
    assert rels and rels[0].detail["duplicate_type"] == "identical_text"
