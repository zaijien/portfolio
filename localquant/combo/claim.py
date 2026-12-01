"""从 AgentReport 抽取 Claim，并执行 C1–C4 / C9–C11 校验。

结构化声明走两阶段解析（combo/finding.py）：
  - A 类（整块拒绝）→ 退回「没有结构化声明」的旧行为，Finding 保留；
  - B 类（字段级降级）→ 只丢对应字段，其余字段照常进入 Claim。

已知能力缺口（设计 §7.1）：
当前 Finding 只有 key/summary/value/tags，unit/basis/time_window 原本拿不到；
evidence 与 finding 之间也没有指针。结构化声明补上了前者，
`evidence_indexes` 补上了后者——但只有在 Agent 真的填了才有。
未填时仍然是 report_level，不假装精确。
"""

from __future__ import annotations

import hashlib
import json
import uuid
from typing import Any

from agents.contract import AgentReport, Evidence, Finding
from combo.basis import program_basis
from combo.finding import dedupe_indexes, parse_structure
from combo.identity import text_evidence_id
from combo.models import Claim, ComboTask, EvidenceRef
from combo.predicates import Vocabulary
from combo.subject import NullSubjectResolver, SubjectResolver
from combo.timewindow import resolve_window


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def _resolve_subject(
    resolver: SubjectResolver, hint: str | None
) -> tuple[str | None, str, str | None]:
    """按单条 finding 的 hint 解析主体。

    **不使用任务级 subject，也不用 event:<id> 兜底**：
    同一次任务里不同 Agent 可能讲不同标的（market 讲指数、news 讲个股），
    共用一个主体会制造出不存在的冲突。
    """
    resolution = resolver(hint)
    return resolution.subject_id, resolution.status, resolution.reason


def _usable_evidence(evidence: list[Evidence]) -> list[Evidence]:
    return [e for e in evidence if e.quote_locatable or e.value is not None]


def _polarity(finding: Finding) -> str:
    tags = {t.lower() for t in finding.tags}
    if {"positive", "bullish"} & tags:
        return "positive"
    if {"negative", "bearish"} & tags:
        return "negative"
    return "na"


def _numeric(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _evidence_ref(subtask_id: str, index: int, ev: Evidence) -> EvidenceRef:
    # C4：既有行为里 evidence_type 恒为 text；raw_data/computed 只在报告显式声明时使用，
    # 本轮不推断，避免改变旧报告的提取结果。
    evidence_type = "text"
    evidence_id = None
    if ev.quote and ev.source_url:
        evidence_id = text_evidence_id(
            source_url=ev.source_url, quote=ev.quote, locator=ev.locator
        )
    return EvidenceRef(
        subtask_id=subtask_id,
        evidence_index=index,
        evidence_type=evidence_type,  # type: ignore[arg-type]
        source_url=ev.source_url,
        # C4：旧 claim 证据引用里用的是 16 位短哈希；完整的 64 位 quote_hash
        # 属于 binding_version=2 的新绑定记录（下一步才产出），此处保持旧格式。
        quote_hash=hashlib.sha256(ev.quote.encode("utf-8")).hexdigest()[:16] if ev.quote else None,
        data_key=None,   # C4：旧行为里未设置，保持 None
        evidence_id=evidence_id,
    )


def _capability(
    *,
    subject_id: str | None,
    value: float | None,
    unit: str | None,
    basis_source: str | None,
    window: dict | None,
    suspicious: bool,
    mapped: bool,
    polarity: str,
    linkage: str,
) -> dict[str, bool]:
    """四个能力位，各自只由自己的条件决定（设计 §6.1）。"""
    metric = (
        value is not None
        and unit is not None
        and not suspicious
        and basis_source in ("program_derived", "human_verified")
        and window is not None
    )
    return {
        "subject_level": subject_id is not None,
        "metric_level": metric,
        "analysis_level": mapped and polarity in ("positive", "negative"),
        "evidence_level": linkage == "exact",
    }


def _basis_source(agent_name: str | None, predicate: str | None,
                  declared: str | None) -> str | None:
    """口径来源：程序能证明的用 program_derived，否则只能算 agent_asserted。"""
    if program_basis(agent_name, predicate) is not None:
        return "program_derived"
    return "agent_asserted" if declared else None


def _effective_basis(agent_name: str | None, predicate: str | None,
                     declared: str | None, notes: list[str]) -> str | None:
    derived = program_basis(agent_name, predicate)
    if derived is not None:
        if declared is not None and declared != derived:
            notes.append(f"basis_overridden:{declared}->{derived}")
        return derived
    return declared


def extract_claims(
    report: AgentReport,
    *,
    run_id: str,
    task: ComboTask,
    vocab: Vocabulary,
    subtask_id: str,
    calendar: list[str] | None = None,
    calendar_version: str = "v1",
    subject_resolver: SubjectResolver | None = None,
    coverage=None,
) -> list[Claim]:
    resolver = subject_resolver or NullSubjectResolver()
    evidence_all = _usable_evidence(report.evidence)
    refs = tuple(_evidence_ref(subtask_id, i, e) for i, e in enumerate(report.evidence))
    # 旧行为：可用证据 = 可定位引文或带数值；与其保持一致（C4）
    usable_refs = tuple(
        _evidence_ref(subtask_id, i, e)
        for i, e in enumerate(report.evidence)
        if e.quote_locatable or e.value is not None
    )
    default_linkage = "report_level" if usable_refs else "none"

    claims: list[Claim] = []
    for finding in report.findings:
        structure = parse_structure(finding)

        # --- 结构化未通过：退回旧行为，Finding 保留 ---
        if structure.structure_check != "pass":
            # 没有结构化声明就没有 subject_hint；不兜底，主体留空
            subject_id, subject_status, subject_reason = _resolve_subject(resolver, None)
            mapped = vocab.lookup(finding.key)
            value = _numeric(finding.value)
            has_evidence = bool(evidence_all)
            kind = "fact" if has_evidence and value is not None else "analysis"
            linkage = default_linkage
            claims.append(
                Claim(
                    claim_id=_new_id("c"),
                    run_id=run_id,
                    kind=kind,
                    produced_by=report.agent_name,
                    agent_name=report.agent_name,
                    subject_id=subject_id,
                    predicate=mapped or finding.key,
                    predicate_original=None if mapped else finding.key,
                    value=value,
                    text=finding.summary,
                    polarity=_polarity(finding),
                    evidence=usable_refs,
                    evidence_linkage=linkage,  # type: ignore[arg-type]
                    mapping_status="mapped" if mapped else "unmapped",
                    mapped_vocab_version=vocab.version if mapped else None,
                    conflict_eligible=bool(mapped) and subject_id is not None,
                    subject_hint=None,
                    subject_status=subject_status,
                    subject_reason=subject_reason,
                    structure_check=structure.structure_check,
                    notes=None if mapped else json.dumps(
                        {"reason": "predicate_not_in_vocabulary", "vocab_version": vocab.version},
                        ensure_ascii=False,
                    ),
                    comparison=_capability(
                        subject_id=subject_id, value=value, unit=None,
                        basis_source=None, window=None, suspicious=False,
                        mapped=bool(mapped), polarity=_polarity(finding), linkage=linkage,
                    ),
                )
            )
            continue

        # --- 结构化通过：使用声明值 ---
        subject_id, subject_status, subject_reason = _resolve_subject(
            resolver, structure.subject_hint)
        mapped_predicate = vocab.lookup(structure.predicate) if structure.predicate else None
        predicate = mapped_predicate or structure.predicate or finding.key
        value = structure.value if structure.value is not None else _numeric(finding.value)

        notes: list[str] = list(structure.notes)
        degraded = list(structure.degraded_fields)

        # 证据索引 → 绑定稳定 ID
        indexes, index_notes = dedupe_indexes(
            structure.evidence_indexes, size=len(report.evidence)
        )
        notes.extend(index_notes)
        bound: list[EvidenceRef] = []
        for index in indexes:
            ref = refs[index]
            if ref.evidence_id or ref.data_key:
                bound.append(ref)
        if bound and indexes:
            linkage = "exact"
        elif structure.evidence_indexes:
            linkage = default_linkage
        else:
            linkage = default_linkage

        # 时间窗
        window = None
        other_exchange = (
            coverage is not None and coverage.manifest_version >= 4
            and subject_id is not None
            and subject_id.startswith(("CN_STOCK_SZSE_", "CN_STOCK_BSE_", "CN_INDEX_SZSE_", "CN_INDEX_BSE_"))
        )
        if structure.time_window and calendar and not other_exchange:
            window_obj, window_notes = resolve_window(
                structure.time_window,
                as_of=task.as_of,
                calendar=calendar,
                calendar_version=calendar_version,
                anchor=structure.window_anchor,
                coverage=coverage,
            )
            notes.extend(window_notes)
            window = window_obj.as_dict() if window_obj else None
        elif structure.time_window:
            notes.append("window_unresolved")

        has_evidence = bool(evidence_all) or bool(bound)
        kind = "fact" if has_evidence and value is not None else "analysis"

        effective_basis = _effective_basis(
            report.agent_name, predicate, structure.measurement_basis, notes)
        basis_source = _basis_source(
            report.agent_name, predicate, structure.measurement_basis)

        claims.append(
            Claim(
                claim_id=_new_id("c"),
                run_id=run_id,
                kind=kind,
                produced_by=report.agent_name,
                agent_name=report.agent_name,
                subject_id=subject_id,
                predicate=predicate,
                predicate_original=None if mapped_predicate else structure.predicate,
                value=value,
                unit=structure.unit,
                time_window=structure.time_window,
                text=finding.summary,
                polarity=_polarity(finding),
                evidence=tuple(bound) if bound else usable_refs,
                evidence_linkage=linkage,  # type: ignore[arg-type]
                mapping_status="mapped" if mapped_predicate else "unmapped",
                mapped_vocab_version=vocab.version if mapped_predicate else None,
                conflict_eligible=bool(mapped_predicate) and subject_id is not None,
                subject_hint=structure.subject_hint,
                subject_status=subject_status,
                subject_reason=subject_reason,
                structure_check="pass",
                measurement_basis=effective_basis,
                measurement_basis_source=basis_source,
                resolved_window=window,
                value_unit_suspicious=structure.value_unit_suspicious,
                evidence_ids=tuple(r.evidence_id for r in bound if r.evidence_id),
                notes=json.dumps(
                    {"degraded": degraded, "notes": notes} if (degraded or notes) else {},
                    ensure_ascii=False,
                ),
                comparison=_capability(
                    subject_id=subject_id, value=value, unit=structure.unit,
                    basis_source=basis_source,
                    window=window, suspicious=structure.value_unit_suspicious,
                    mapped=bool(mapped_predicate), polarity=_polarity(finding), linkage=linkage,
                ),
            )
        )
    return claims


# ---------------------------------------------------------------------------
# 校验（C1–C4 / C10 / C11）
# ---------------------------------------------------------------------------


def validate_claim(claim: Claim, *, run_id: str, known_claim_ids: set[str]) -> list[str]:
    problems: list[str] = []

    if claim.run_id != run_id:
        problems.append(f"claim 属于 run {claim.run_id}，与目标 run {run_id} 不一致")

    if claim.kind == "fact" and claim.produced_by == "orchestrator":
        problems.append("C1：orchestrator 不得产生 fact")

    if claim.kind == "analysis" and not claim.evidence and not claim.parents:
        problems.append("C2：analysis 缺少证据与 parent")

    if claim.kind == "inference" and not claim.parents:
        problems.append("C3：inference 必须至少有一个 parent")

    if claim.kind == "unknown" and not (claim.reason and claim.reason.strip()):
        problems.append("C4：unknown 必须给出 reason")

    if claim.kind == "fact" and not claim.evidence:
        problems.append("C10：fact 缺少可用证据")

    if claim.mapping_status == "unmapped" and claim.conflict_eligible:
        problems.append("C11：unmapped 的 claim 不得标记 conflict_eligible")

    for parent in claim.parents:
        if parent not in known_claim_ids:
            problems.append(f"C5：parent {parent} 不存在")

    return problems
