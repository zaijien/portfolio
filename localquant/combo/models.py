"""协作层数据模型。

原则：Claim / Relation 是纯数据对象，不依赖数据库，便于 fixture 直接构造。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

Kind = Literal["fact", "analysis", "inference", "unknown"]
Polarity = Literal["positive", "negative", "neutral", "na"]
MappingStatus = Literal["mapped", "unmapped"]
EvidenceLinkage = Literal["exact", "report_level", "none"]
EvidenceType = Literal["text", "raw_data", "computed"]
DuplicateType = Literal[
    "identical_text", "shared_source", "shared_module",
    "reproducible_computation", "independent_computation", "incomparable_metric",
]

RELATION_KINDS: tuple[str, ...] = (
    "fact_conflict", "metric_conflict", "analysis_conflict", "apparent_conflict",
    "evidence_duplicate", "as_of_mismatch", "missing_information",
)

#: 计入「交叉验证」的重复类型（shared_module 不算）
CROSS_VALIDATION_TYPES: frozenset[str] = frozenset(
    {"reproducible_computation", "independent_computation"}
)


@dataclass(frozen=True)
class ComboTask:
    logical_task_id: str
    as_of: str
    question: str
    agents: list[str]
    required_capabilities: list[str]
    event_id: str | None = None
    subject_instrument_id: str | None = None


@dataclass(frozen=True)
class ComputationProvenance:
    metric_definition: str
    price_adjustment: str
    data_time_range: str
    input_source: str
    implementation: str
    method_version: str
    tolerance: float = 1e-6


@dataclass(frozen=True)
class EvidenceRef:
    subtask_id: str
    evidence_index: int
    evidence_type: EvidenceType = "text"
    source_url: str | None = None
    quote_hash: str | None = None
    data_key: str | None = None
    computation: ComputationProvenance | None = None
    #: 全局证据身份（不含 subtask）；放在末尾以保持既有位置参数兼容
    evidence_id: str | None = None


@dataclass(frozen=True)
class Claim:
    claim_id: str
    run_id: str
    kind: Kind
    produced_by: str
    subject_id: str
    predicate: str
    text: str
    agent_name: str | None = None
    predicate_original: str | None = None
    value: float | None = None
    unit: str | None = None
    measurement_basis: str | None = None
    time_window: str | None = None
    polarity: Polarity = "na"
    parents: tuple[str, ...] = ()
    evidence: tuple[EvidenceRef, ...] = ()
    evidence_linkage: EvidenceLinkage = "none"
    reason: str | None = None
    isolated: bool = False
    mapping_status: MappingStatus = "mapped"
    mapped_vocab_version: str | None = None
    conflict_eligible: bool = True
    notes: str | None = None

    # --- 结构化声明解析结果（设计 §2.2 / §6）---
    # --- 主体解析痕迹（可追溯）---
    subject_hint: str | None = None          # Agent 给出的原始线索
    subject_status: str = "no_hint"          # resolved | no_hint | not_found | ambiguous | invalid_hint
    subject_reason: str | None = None

    structure_check: str = "absent"          # absent | pass | failed:<rule>
    measurement_basis_source: str | None = None   # program_derived | agent_asserted | human_verified
    resolved_window: dict | None = None      # {start,end,anchor,calendar_id,calendar_version,inclusive}
    value_unit_suspicious: bool = False
    evidence_ids: tuple[str, ...] = ()       # 全局证据身份（不含 subtask）
    comparison: dict | None = None           # 四个能力位

    @property
    def usable(self) -> bool:
        """能否参与综合判断与冲突检测。"""
        return not self.isolated


@dataclass(frozen=True)
class Relation:
    kind: str
    claim_a: str | None
    claim_b: str | None
    detail: dict[str, Any]


@dataclass
class SubtaskResult:
    subtask_id: str
    agent_name: str
    capability: str
    status: str
    outcome_kind: str | None
    as_of: str
    report: Any | None = None
    error: str | None = None


@dataclass
class ComboResult:
    run_id: str
    logical_task_id: str
    status: str
    claims: list[Claim] = field(default_factory=list)
    relations: list[Relation] = field(default_factory=list)
    subtasks: list[SubtaskResult] = field(default_factory=list)
    missing_capabilities: list[str] = field(default_factory=list)
    quarantined_capabilities: list[str] = field(default_factory=list)
    rejected_claims: int = 0
    degradation_reason: str | None = None

    def by_kind(self, kind: str) -> list[Claim]:
        return [c for c in self.claims if c.kind == kind and c.usable]

    @property
    def can_support_full_prediction(self) -> bool:
        return self.status == "completed" and not self.missing_capabilities
