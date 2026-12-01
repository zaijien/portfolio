"""Pre-registered rolling validation for the fixed all-A benchmark."""

from hashlib import sha256
from pathlib import Path

from pydantic import Field, model_validator

from strategies.action_ledger import fingerprint
from strategies.all_a_benchmark import run_evidence, verify_tape
from strategies.all_a_evidence import Record
from strategies.all_a_legacy import V1, replay_v1
from strategies.momentum_validation import Fold


class AllAValidationPlan(Record):
    hypothesis: str = Field(min_length=1, max_length=2000)
    failure_condition: str = Field(min_length=1, max_length=2000)
    min_excess: float
    max_drawdown: float = Field(ge=0, le=1)
    folds: list[Fold] = Field(min_length=2, max_length=12)
    final: Fold

    @model_validator(mode="after")
    def independent_validation_windows(self):
        windows = [fold.validation for fold in [*self.folds, self.final]]
        if any(left.end >= right.start for left, right in zip(windows, windows[1:])):
            raise ValueError("样本外区间必须按时间前移且互不重叠")
        return self


def register(tape: dict, plan: AllAValidationPlan) -> dict:
    if tape.get("engine") == V1:
        return replay_v1(tape, "register", plan=plan.model_dump(mode="json"))
    request, _ = verify_tape(tape)
    return _receipt(tape, plan, request)


def _receipt(tape, plan, request):
    for fold in [*plan.folds, plan.final]:
        if not request.start <= fold.train.start < fold.validation.end <= request.end:
            raise ValueError("预登记验证窗超出冻结研究区间")
    receipt = {"tape_sha256": tape["sha256"], "plan": plan.model_dump(mode="json"),
               "source_sha256": sha256(Path(__file__).read_bytes().replace(b"\r\n", b"\n")).hexdigest()}
    return {**receipt, "sha256": fingerprint(receipt)}


def validate(tape: dict, receipt: dict) -> dict:
    if tape.get("engine") == V1:
        return replay_v1(tape, "validate", receipt=receipt)
    request, data = verify_tape(tape)
    plan = AllAValidationPlan.model_validate(receipt["plan"])
    if _receipt(tape, plan, request) != receipt:
        raise ValueError("验证计划、引擎或冻结输入与登记不一致")

    def evaluate(fold):
        stages = {}
        for name in ("train", "validation"):
            window = getattr(fold, name)
            scoped = request.model_copy(update={"start": window.start, "end": window.end})
            slice_hash = fingerprint({"parent": tape["sha256"], "request": scoped.model_dump(mode="json")})
            result = run_evidence(data, scoped, slice_hash)
            stages[name] = {"start": window.start, "end": window.end, "status": result["status"],
                            "tape_sha256": result["tape_sha256"], "issues": result["issues"]}
            if result["status"] == "complete":
                stages[name]["metrics"] = result["momentum"]["metrics"]
        if any(part["status"] != "complete" for part in stages.values()):
            verdict = "insufficient_evidence"
        elif (stages["validation"]["metrics"]["excess_vs_eligible_equal_weight"] >= plan.min_excess
              and stages["validation"]["metrics"]["max_drawdown"] <= plan.max_drawdown):
            verdict = "passed"
        else:
            verdict = "failed"
        return {**stages, "verdict": verdict}

    folds = [evaluate(fold) for fold in plan.folds]
    final = evaluate(plan.final) if all(fold["verdict"] == "passed" for fold in folds) else None
    status = "sealed" if final and final["verdict"] in ("passed", "failed") else "holdout_not_qualified"
    result = {"status": status, "evidence_scope": data.scope, "receipt": receipt, "folds": folds, "final": final}
    return {**result, "sha256": fingerprint(result)}
