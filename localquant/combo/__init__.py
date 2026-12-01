"""多 Agent 协作 V1（MILESTONE-01）。

对外只暴露 run_combo / ComboTask / ComboResult / 词表与报告渲染。
"""

from combo.models import (
    Claim,
    ComboResult,
    ComboTask,
    ComputationProvenance,
    EvidenceRef,
    Relation,
    SubtaskResult,
)
from combo.predicates import Vocabulary
from combo.report import render
from combo.runner import aggregate_status, reconcile, run_combo
from combo.synth import LlmSynthesizer, make_unknown, null_synthesizer

__all__ = [
    "Claim",
    "ComboResult",
    "ComboTask",
    "ComputationProvenance",
    "EvidenceRef",
    "Relation",
    "SubtaskResult",
    "Vocabulary",
    "aggregate_status",
    "reconcile",
    "render",
    "run_combo",
    "LlmSynthesizer",
    "make_unknown",
    "null_synthesizer",
]
