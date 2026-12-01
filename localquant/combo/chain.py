"""引用链校验：C5（同 run）、C6（DAG + 深度 ≤3）、C12（链上每层都可用）。

C6 与 C12 是两件事：
  - C6 限制链的**长度**，防止追溯无限增长；
  - C12 限制链的**成分**，防止非法证据沿引用链间接进入结论。

只看直接 parent 是不够的：一条「合法 Inference → 合法 Analysis → 非法证据」的链，
在只校验直接 parent 时完全合规。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from combo.models import Claim, SubtaskResult

MAX_DEPTH = 3

#: 这些 outcome 表示该报告不可用于综合判断
_UNUSABLE_OUTCOMES = frozenset({"contract_violation", "failed_to_run"})


@dataclass
class ChainResult:
    problems: dict[str, list[str]] = field(default_factory=dict)
    depths: dict[str, int] = field(default_factory=dict)

    def add(self, claim_id: str, problem: str) -> None:
        self.problems.setdefault(claim_id, []).append(problem)

    @property
    def ok(self) -> bool:
        return not self.problems

    def blocked(self) -> set[str]:
        return set(self.problems)


def validate_chains(
    claims: list[Claim],
    *,
    subtask_by_agent: dict[str, SubtaskResult] | None = None,
) -> ChainResult:
    by_id = {c.claim_id: c for c in claims}
    result = ChainResult()
    subtask_by_agent = subtask_by_agent or {}

    def source_usable(claim: Claim) -> bool:
        if claim.isolated:
            return False
        if claim.agent_name is None:
            return True
        subtask = subtask_by_agent.get(claim.agent_name)
        if subtask is None:
            return True
        return (subtask.outcome_kind or "ok") not in _UNUSABLE_OUTCOMES

    # C5：parent 必须存在
    for claim in claims:
        for parent in claim.parents:
            if parent not in by_id:
                result.add(claim.claim_id, f"C5：parent {parent} 不存在于本次 run")

    # C6 + C12：DFS，带环检测与可用性传播
    depth_cache: dict[str, int] = {}
    visiting: set[str] = set()

    def walk(claim_id: str, path: tuple[str, ...]) -> int:
        claim = by_id[claim_id]
        if claim_id in visiting:
            result.add(claim.claim_id, "C6：引用链存在环")
            return 0
        if claim_id in depth_cache:
            return depth_cache[claim_id]

        visiting.add(claim_id)
        deepest = 0
        for parent_id in claim.parents:
            parent = by_id.get(parent_id)
            if parent is None:
                continue
            # C12：链上每一层都必须可用
            if not parent.usable:
                result.add(claim_id, f"C12：链上 parent {parent_id} 已被隔离")
            if not source_usable(parent):
                result.add(claim_id, f"C12：链上 parent {parent_id} 来自不可用报告")
            deepest = max(deepest, walk(parent_id, path + (parent_id,)) + 1)
        visiting.discard(claim_id)

        depth = deepest
        depth_cache[claim_id] = depth
        if depth > MAX_DEPTH:
            result.add(claim_id, f"C6：引用链深度 {depth} 超过 {MAX_DEPTH}")
        return depth

    for claim in claims:
        result.depths[claim.claim_id] = walk(claim.claim_id, (claim.claim_id,))

    # C12 传播：祖先被污染时，依赖它的 claim 也必须被拦。
    # 只标记直接 parent 不够——污染会沿着引用链向上扩散。
    changed = True
    while changed:
        changed = False
        blocked = result.blocked()
        for claim in claims:
            if claim.claim_id in blocked:
                continue
            for parent in claim.parents:
                if parent in blocked:
                    result.add(
                        claim.claim_id,
                        f"C12：ancestor {parent} 被阻断，本 claim 随之阻断",
                    )
                    changed = True
                    break

    return result
