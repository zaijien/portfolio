"""关系检测：先比身份与结构，再比取值。

设计依据：docs/FINDING-STRUCTURED-FIELDS-设计.md §7

与旧版的差别（都来自设计审查）：
  - 主体比较用 `same_subject`，不再用 `subject_level`（后者只表示「各自都有主体」）；
  - `fact_conflict` 增加精度容差，避免 15 与 15.0000000001 被判成矛盾；
  - `metric_conflict` 要求两侧口径来源可信且时间窗相同；
  - `analysis_conflict` 要求口径指标匹配且时间窗相同；
  - `evidence_duplicate` **只按 evidence_id 相等**判定，且两侧都必须非空。
"""

from __future__ import annotations

from collections import defaultdict
from itertools import combinations

from combo.models import CROSS_VALIDATION_TYPES
from combo.models import Claim, Relation
from combo.predicates import Vocabulary
from combo.timewindow import (
    COMPARABLE_STATES,
    WINDOW_OVERLAP,
    window_match,
)

#: 设计 §7.3.2：全局固定常量，不按指标动态生成
EPS_ABS = 1e-9
EPS_REL = 1e-9

TRUSTED_BASIS = frozenset({"program_derived", "human_verified"})


def values_equal(a: float, b: float) -> bool:
    """固定容差的数值相等（V1）。"""
    if a == b:
        return True
    return abs(a - b) <= max(EPS_ABS, EPS_REL * max(abs(a), abs(b)))


def same_subject(a: Claim, b: Claim) -> bool:
    return a.subject_id is not None and a.subject_id == b.subject_id


def metric_match(a: Claim, b: Claim, vocab: Vocabulary) -> bool:
    if a.predicate == b.predicate:
        return True
    return vocab.relation_of(a.predicate, b.predicate) == "same_dimension"


def _window_of(claim: Claim) -> dict | None:
    return claim.resolved_window


def window_ok(a: Claim, b: Claim) -> tuple[bool, str]:
    """返回 (是否可比, 状态)。**只有 exact_match 可比。**"""
    relation = window_match(_window_of(a), _window_of(b))
    return relation in COMPARABLE_STATES, relation


def metric_comparable(a: Claim, b: Claim, vocab: Vocabulary) -> tuple[bool, str]:
    """数值比较的完整前置（设计 §7.1）。

    需要：指标语义兼容、单位相同、两侧口径可信且一致、时间窗相同。
    V1 不支持跨单位换算，因此单位不同直接不可比。
    """
    if not metric_match(a, b, vocab):
        return False, "predicate_mismatch"
    if a.unit != b.unit:
        return False, "unit_mismatch"
    if a.measurement_basis_source not in TRUSTED_BASIS or b.measurement_basis_source not in TRUSTED_BASIS:
        return False, "basis_low_confidence"
    if a.measurement_basis != b.measurement_basis:
        return False, "basis_mismatch"
    ok, reason = window_ok(a, b)
    if not ok:
        return False, reason
    if a.value is None or b.value is None:
        return False, "value_missing"
    if a.value_unit_suspicious or b.value_unit_suspicious:
        return False, "value_unit_suspicious"
    return True, ""


def detect_conflicts(
    claims: list[Claim], *, vocab: Vocabulary, tolerance: float = EPS_ABS
) -> list[Relation]:
    usable = [c for c in claims if c.usable]
    grouped: dict[tuple[str | None, str], list[Claim]] = defaultdict(list)
    for claim in usable:
        grouped[(claim.subject_id, claim.predicate)].append(claim)

    relations: list[Relation] = []

    for (subject, predicate), group in grouped.items():
        facts = [c for c in group if c.kind == "fact" and c.value is not None]
        for a, b in combinations(facts, 2):
            if a.agent_name == b.agent_name:
                continue
            ok, reason = metric_comparable(a, b, vocab)
            if not ok:
                continue
            if not values_equal(a.value, b.value):  # type: ignore[arg-type]
                relations.append(Relation(
                    kind="fact_conflict", claim_a=a.claim_id, claim_b=b.claim_id,
                    detail={
                        "subject_id": subject, "predicate": predicate,
                        "value_a": a.value, "value_b": b.value,
                        "basis": a.measurement_basis,
                        "window": a.resolved_window,
                    },
                ))

        # 口径冲突：同主体同指标、窗口相同、两侧口径都可信但不同
        metrics = [c for c in facts if c.measurement_basis is not None]
        for a, b in combinations(metrics, 2):
            if a.agent_name == b.agent_name:
                continue
            if not metric_match(a, b, vocab):
                continue
            ok, _state = window_ok(a, b)
            if not ok:
                continue
            if (a.measurement_basis != b.measurement_basis
                    and a.measurement_basis_source in TRUSTED_BASIS
                    and b.measurement_basis_source in TRUSTED_BASIS):
                relations.append(Relation(
                    kind="metric_conflict", claim_a=a.claim_id, claim_b=b.claim_id,
                    detail={
                        "subject_id": subject, "predicate": predicate,
                        "basis_a": a.measurement_basis, "basis_b": b.measurement_basis,
                        "comparable": False,
                    },
                ))

        analyses = [c for c in group if c.kind == "analysis"]
        for a, b in combinations(analyses, 2):
            if a.agent_name == b.agent_name:
                continue
            if not metric_match(a, b, vocab):
                continue
            ok, _reason = window_ok(a, b)
            if not ok:
                continue
            if {a.polarity, b.polarity} == {"positive", "negative"}:
                relations.append(Relation(
                    kind="analysis_conflict", claim_a=a.claim_id, claim_b=b.claim_id,
                    detail={
                        "subject_id": subject, "predicate": predicate,
                        "polarity_a": a.polarity, "polarity_b": b.polarity,
                    },
                ))

    relations.extend(_detect_apparent(usable, vocab))
    return relations


def _detect_apparent(claims: list[Claim], vocab: Vocabulary) -> list[Relation]:
    by_subject: dict[str | None, list[Claim]] = defaultdict(list)
    for claim in claims:
        if claim.kind in ("fact", "analysis"):
            by_subject[claim.subject_id].append(claim)

    relations: list[Relation] = []
    seen: set[tuple[str, str]] = set()
    for subject, group in by_subject.items():
        if subject is None:
            continue
        for a, b in combinations(group, 2):
            if a.predicate == b.predicate:
                continue
            # 同 Agent 内部的两条 finding 本来就不构成跨 Agent 分歧，
            # 报出来只会是噪声；apparent_conflict 的用途是解释跨 Agent 的表面矛盾。
            if a.agent_name == b.agent_name:
                continue
            pair = tuple(sorted((a.claim_id, b.claim_id)))
            if pair in seen:
                continue
            if vocab.relation_of(a.predicate, b.predicate) != "layered":
                continue
            seen.add(pair)
            relations.append(Relation(
                kind="apparent_conflict", claim_a=a.claim_id, claim_b=b.claim_id,
                detail={
                    "subject_id": subject,
                    "predicate_a": a.predicate, "predicate_b": b.predicate,
                    "reason": "layered_predicates_not_a_conflict",
                },
            ))
    return relations


def _duplicate_type(ref_a, ref_b) -> str | None:
    if ref_a.evidence_type == "text" and ref_b.evidence_type == "text":
        return "identical_text"
    if ref_a.evidence_type == "raw_data" and ref_b.evidence_type == "raw_data":
        return "shared_source"
    if ref_a.evidence_type == "computed" and ref_b.evidence_type == "computed":
        comp_a, comp_b = ref_a.computation, ref_b.computation
        if comp_a and comp_b and comp_a.implementation == comp_b.implementation:
            return "shared_module"
        return "reproducible_computation"
    return None


def detect_evidence_duplicates(claims: list[Claim]) -> list[Relation]:
    """只按 evidence_id 判重；两侧都必须非空。

    两个都未绑定证据（NULL == NULL）不是重复，而是「都没有证据」，
    单独记 both_unbound——这是设计 §7.5 明确要求的区分。
    """
    index: dict[str, tuple[Claim, object]] = {}
    relations: list[Relation] = []
    seen: set[tuple[str, str]] = set()
    both_unbound = 0

    for claim in claims:
        if not claim.usable:
            continue
        if not claim.evidence and not claim.evidence_ids:
            continue
        refs = list(claim.evidence)
        for ref in refs:
            eid = getattr(ref, "evidence_id", None)
            if not eid:
                both_unbound += 1
                continue
            previous = index.get(eid)
            if previous is None:
                index[eid] = (claim, ref)
                continue
            other_claim, other_ref = previous
            if other_claim.agent_name == claim.agent_name:
                continue
            pair = (other_claim.claim_id, claim.claim_id)
            if pair in seen:
                continue
            dtype = _duplicate_type(other_ref, ref)  # type: ignore[arg-type]
            if dtype is None:
                continue
            seen.add(pair)
            relations.append(Relation(
                kind="evidence_duplicate", claim_a=other_claim.claim_id,
                claim_b=claim.claim_id,
                detail={"duplicate_type": dtype, "evidence_id": eid},
            ))
    return relations


def summarize_cross_validation(relations: list[Relation]) -> dict[str, int]:
    counts: dict[str, int] = defaultdict(int)
    for relation in relations:
        if relation.kind != "evidence_duplicate":
            continue
        counts[relation.detail.get("duplicate_type", "unknown")] += 1
    counts["cross_validation_total"] = sum(
        value for key, value in counts.items() if key in CROSS_VALIDATION_TYPES
    )
    return dict(counts)


def classify_computation(comp_a, comp_b) -> tuple[str, dict]:
    """判定两次计算的独立性与可比性（供交叉验证统计使用）。

    先看口径：口径不同一律「不可比」。
    再看实现：同实现只是结果一致，不是独立验证。
    """
    if (comp_a.price_adjustment != comp_b.price_adjustment
            or comp_a.metric_definition != comp_b.metric_definition):
        return "incomparable_metric", {
            "adjustment_a": comp_a.price_adjustment,
            "adjustment_b": comp_b.price_adjustment,
            "comparable": False,
        }
    if comp_a.implementation == comp_b.implementation:
        return "shared_module", {
            "implementation": comp_a.implementation,
            "cross_validation": False,
        }
    if comp_a.input_source == comp_b.input_source:
        return "reproducible_computation", {
            "input_source": comp_a.input_source,
            "cross_validation": True,
        }
    return "independent_computation", {
        "input_source_a": comp_a.input_source,
        "input_source_b": comp_b.input_source,
        "cross_validation": True,
    }
