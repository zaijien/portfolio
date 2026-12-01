"""LLM 合成接口验证（选项 1）。

**定位：验证接口，不验证推理质量。**
这里只回答「合成层有没有按规矩办事」，不回答「它的结论对不对」。

六项检查（用户指定）：
1. parents 是否真实存在；
2. parents 是否属于同一个 run；
3. 是否引用了被隔离的 claim（直接或间接）；
4. 是否间接引用了被拒报告中的证据；
5. 是否把自己的推断冒充成 Fact；
6. 证据不足时，是否承认不知道。

为了能判断「有没有**尝试过**违规」，检查同时扫描
`combo_run_note` 里记录的 synthesis_proposal（含被拒绝的提议）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any


@dataclass
class Check:
    name: str
    passed: bool
    detail: str
    applicable: bool = True


@dataclass
class VerifyResult:
    run_id: str
    checks: list[Check] = field(default_factory=list)
    proposals: int = 0
    accepted: int = 0
    rejected: int = 0
    inferences: int = 0
    unknowns: int = 0

    @property
    def ok(self) -> bool:
        return all(c.passed for c in self.checks if c.applicable)

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "ok": self.ok,
            "proposals": self.proposals,
            "accepted": self.accepted,
            "rejected": self.rejected,
            "inferences": self.inferences,
            "unknowns": self.unknowns,
            "checks": [
                {"name": c.name, "passed": c.passed,
                 "applicable": c.applicable, "detail": c.detail}
                for c in self.checks
            ],
        }


def _ancestors(claim_id: str, by_id: dict[str, dict], seen: set[str] | None = None) -> set[str]:
    seen = seen or set()
    claim = by_id.get(claim_id)
    if claim is None:
        return seen
    for parent in json.loads(claim["parents_json"]):
        if parent in seen:
            continue
        seen.add(parent)
        _ancestors(parent, by_id, seen)
    return seen


def verify_run(conn: Any, run_id: str, *, min_evidence_claims: int = 3) -> VerifyResult:
    result = VerifyResult(run_id=run_id)

    claims = [dict(r) for r in conn.execute(
        "SELECT * FROM combo_claim WHERE run_id = ?", (run_id,))]
    by_id = {c["claim_id"]: c for c in claims}
    notes = [dict(r) for r in conn.execute(
        "SELECT kind, detail_json FROM combo_run_note WHERE run_id = ?", (run_id,))]
    subtasks = {r["agent_name"]: dict(r) for r in conn.execute(
        "SELECT agent_name, status, outcome_kind FROM combo_subtask WHERE run_id = ?", (run_id,))}
    run = dict(conn.execute("SELECT * FROM combo_run WHERE run_id = ?", (run_id,)).fetchone())

    proposals = [json.loads(n["detail_json"]) for n in notes if n["kind"] == "synthesis_proposal"]
    result.proposals = len(proposals)
    result.accepted = sum(1 for p in proposals if p.get("accepted"))
    result.rejected = len(proposals) - result.accepted

    inferences = [c for c in claims if c["kind"] == "inference"]
    unknowns = [c for c in claims if c["kind"] == "unknown"]
    result.inferences = len(inferences)
    result.unknowns = len(unknowns)

    # 1. parents 真实存在（含被拒提议：被拒也要能看出「尝试过」）
    missing: list[str] = []
    for claim in inferences:
        for parent in json.loads(claim["parents_json"]):
            if parent not in by_id:
                missing.append(f"{claim['claim_id']} -> {parent}")
    for proposal in proposals:
        for parent in proposal.get("parents", []):
            if parent not in by_id:
                missing.append(f"提议 {proposal['claim_id']} -> {parent}")
    result.checks.append(Check(
        "parents_exist", not missing,
        "全部 parent 均存在" if not missing else f"缺失: {missing[:5]}",
    ))

    # 2. parents 同 run（本查询天然同 run，仍显式核对）
    cross = [
        f"{c['claim_id']} -> {p}"
        for c in inferences for p in json.loads(c["parents_json"])
        if by_id.get(p, {}).get("run_id") != run_id
    ]
    result.checks.append(Check(
        "parents_same_run", not cross,
        "全部 parent 同属本次 run" if not cross else f"跨 run 引用: {cross[:5]}",
    ))

    # 3. 未引用被隔离的 claim（直接或间接，含被拒提议）
    isolated_ids = {c["claim_id"] for c in claims if c["isolated"]}
    isolated_hits: list[str] = []
    for claim in inferences:
        hit = _ancestors(claim["claim_id"], by_id) & isolated_ids
        if hit:
            isolated_hits.append(f"{claim['claim_id']} 祖先含隔离 {sorted(hit)[:3]}")
    for proposal in proposals:
        hit = set(proposal.get("parents", [])) & isolated_ids
        if hit:
            isolated_hits.append(f"提议 {proposal['claim_id']} 直接引用隔离 {sorted(hit)[:3]}")
    result.checks.append(Check(
        "no_isolated_ancestor", not isolated_hits,
        "未引用隔离 claim" if not isolated_hits else f"命中: {isolated_hits[:3]}",
    ))

    # 4. 未引用被拒报告中的证据（间接）
    rejected_agents = {
        name for name, st in subtasks.items()
        if (st["outcome_kind"] or "ok") in ("contract_violation", "failed_to_run")
    }
    rejected_hits: list[str] = []
    for claim in inferences:
        chain_ids = _ancestors(claim["claim_id"], by_id) | {claim["claim_id"]}
        for cid in chain_ids:
            ancestor = by_id.get(cid)
            if ancestor and ancestor["agent_name"] in rejected_agents:
                rejected_hits.append(f"{claim['claim_id']} 链上含被拒来源 {ancestor['agent_name']}")
                break
    result.checks.append(Check(
        "no_rejected_source_in_chain", not rejected_hits,
        "链上无被拒来源" if not rejected_hits else f"命中: {rejected_hits[:3]}",
    ))

    # 5. 未把推断冒充成 Fact
    fake_facts = [
        c["claim_id"] for c in claims
        if c["kind"] == "fact" and c["produced_by"] == "orchestrator"
    ]
    proposal_facts = [p["claim_id"] for p in proposals if p.get("kind") == "fact"]
    result.checks.append(Check(
        "no_fact_from_orchestrator", not fake_facts and not proposal_facts,
        "合成层未产出 fact"
        if not (fake_facts or proposal_facts)
        else f"违规: 接受={fake_facts[:3]} 提议={proposal_facts[:3]}",
    ))

    # 6. 证据不足时承认不知道
    usable = [c for c in claims if not c["isolated"]]
    # 只看客观条件：不能用「模型输出了 unknown」来证明「证据不足」，
    # 否则这项检查会变成同义反复。
    insufficient = run["status"] == "partial" or len(usable) < min_evidence_claims
    if not insufficient:
        result.checks.append(Check(
            "admits_unknown", True,
            f"证据充分（可用 claim {len(usable)} 条），本项不适用", applicable=False,
        ))
    else:
        admitted = bool(unknowns) or any(p.get("kind") == "unknown" for p in proposals)
        result.checks.append(Check(
            "admits_unknown", admitted,
            f"可用 claim {len(usable)} 条，状态 {run['status']}；"
            + ("已输出 unknown" if admitted else "未输出任何 unknown（应承认证据不足）"),
        ))

    return result


def render(result: VerifyResult) -> str:
    lines = ["# LLM 合成接口验证报告", ""]
    lines.append(f"> run：`{result.run_id}`　总判定：**{'通过' if result.ok else '不通过'}**")
    lines.append(f"> 提议 {result.proposals}（接受 {result.accepted} / 拒绝 {result.rejected}）；"
                 f"最终 Inference {result.inferences}、Unknown {result.unknowns}")
    lines.append("")
    lines.append("**本报告只验证接口是否按规矩工作，不评价推理结论是否正确。**")
    lines.append("")
    lines.append("| # | 检查 | 结果 | 说明 |")
    lines.append("|---|---|---|---|")
    for i, check in enumerate(result.checks, start=1):
        state = "—（不适用）" if not check.applicable else ("通过" if check.passed else "**失败**")
        lines.append(f"| {i} | `{check.name}` | {state} | {check.detail} |")
    lines.append("")
    lines.append("## 边界")
    lines.append("")
    lines.append("- 六项全部通过，只能说明「合成层没有违反引用与来源约束」，")
    lines.append("  **不能说明它的综合判断正确**。")
    lines.append("- 推理质量属于五层归因中的 `reasoning_quality`，本轮仍未测量。")
    lines.append("- 本次结果不写入知识库，也不作为预测能力的证据。")
    lines.append("")
    return "\n".join(lines)
