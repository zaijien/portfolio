"""组合报告渲染。

第一责任是不夸大：
  - 未映射 claim 占比必须显示（它决定冲突检测的覆盖面）；
  - 空的地方写「没有」，不写「无异常」；
  - 明确区分「流程通过」与「推理质量」。
"""

from __future__ import annotations

from collections import Counter

from combo.models import ComboResult, Claim
from combo.relations import summarize_cross_validation

KIND_LABEL = {
    "fact": "事实 Fact",
    "analysis": "分析 Analysis",
    "inference": "推断 Inference",
    "unknown": "未知 Unknown",
}


def render(result: ComboResult, *, run_row: dict | None = None) -> str:
    lines: list[str] = []
    add = lines.append
    claims = result.claims
    usable = [c for c in claims if c.usable]

    add("# 组合研究结果")
    add("")
    add(f"> run：`{result.run_id}`　逻辑任务：`{result.logical_task_id}`")
    add(f"> 状态：**{result.status}**　"
        f"可否形成完整预测：{'是' if result.can_support_full_prediction else '否'}")
    if run_row:
        add(f"> as_of：{run_row.get('as_of')}　问题：{run_row.get('question')}")
    add("")

    if result.degradation_reason:
        add(f"**降级原因**：{result.degradation_reason}")
        add("")

    # 1 子任务
    add("## 1. 子任务")
    add("")
    add("| Agent | 状态 | outcome | 说明 |")
    add("|---|---|---|---|")
    for st in result.subtasks:
        add(f"| {st.agent_name} | {st.status} | {st.outcome_kind or '—'} | "
            f"{(st.error or '—')[:60]} |")
    add("")
    if result.missing_capabilities:
        add(f"- 缺失能力：{', '.join(result.missing_capabilities)}")
    if result.quarantined_capabilities:
        add(f"- 被隔离（as_of 不一致）：{', '.join(result.quarantined_capabilities)}")
    add("")

    # 2 分层内容
    add("## 2. 分层内容")
    add("")
    for kind in ("fact", "analysis", "inference", "unknown"):
        subset = [c for c in usable if c.kind == kind]
        add(f"### {KIND_LABEL[kind]}（{len(subset)}）")
        add("")
        if not subset:
            add("无。")
            add("")
            continue
        for claim in subset:
            extra = []
            if claim.predicate_original:
                extra.append(f"未映射原词 `{claim.predicate_original}`")
            if claim.parents:
                extra.append(f"parents={len(claim.parents)}")
            if claim.reason:
                extra.append(f"原因：{claim.reason}")
            suffix = f"（{'；'.join(extra)}）" if extra else ""
            add(f"- `{claim.predicate}` {claim.text}{suffix}")
        add("")

    # 3 映射覆盖
    unmapped = [c for c in claims if c.mapping_status == "unmapped"]
    eligible = [c for c in usable if c.conflict_eligible]
    add("## 3. 结构化覆盖情况")
    add("")
    add("| 项 | 值 |")
    add("|---|---|")
    add(f"| claim 总数 | {len(claims)} |")
    add(f"| 未映射（predicate 不在词表） | {len(unmapped)}"
        f"（{len(unmapped) / len(claims) * 100:.0f}%）" if claims else "| 未映射 | 0 |")
    add(f"| 可参与冲突检测 | {len(eligible)} |")
    add(f"| 证据关联方式 | {dict(Counter(c.evidence_linkage for c in claims))} |")
    add("")
    add("> 未映射比例高，说明当前 AgentReport 提供不了足够的结构化字段——"
        "这不是失败，而是**冲突检测的实际覆盖面**。报告不得据此宣称冲突检测有效。")
    add("")

    # 4 关系
    add("## 4. 关系")
    add("")
    if not result.relations:
        add("无。")
    else:
        add("| 类型 | 数量 |")
        add("|---|---|")
        for kind, count in Counter(r.kind for r in result.relations).most_common():
            add(f"| {kind} | {count} |")
        add("")
        cross = summarize_cross_validation(result.relations)
        if cross:
            add(f"证据重复细分：{cross}")
            add("")
            add("> `shared_module` 只表示结果一致；只有 `reproducible_computation` 与 "
                "`independent_computation` 计入交叉验证。")
            add("")

    # 5 边界
    add("## 5. 本报告的边界")
    add("")
    add("- 本报告检验的是**协作流程是否正确**，不是推理质量是否合格。")
    add("- 推理质量属于五层归因中的 `reasoning_quality`，当前仍未测量的层。")
    add("- `completed` 只表示必需能力都成功且可用，不表示结论正确。")
    add("")
    return "\n".join(lines)
