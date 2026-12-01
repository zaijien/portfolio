"""评估报告（EVAL-V1）。

写法约束：
  - 指标分开列，不给总分；
  - 失败必须逐条列出，不做「部分通过」的模糊表述；
  - V1 没覆盖的东西要写在报告里，而不是留在脑子里。
"""

from __future__ import annotations

from typing import Any


def _pct(value: float | None) -> str:
    return "—" if value is None else f"{value * 100:.0f}%"


def render(summary: dict[str, Any], suite: dict[str, Any], *, suite_id: str) -> str:
    lines: list[str] = []
    add = lines.append

    add("# EVAL-V1 统一评估集报告")
    add("")
    add(f"> 评估集：`{suite_id}`　版本：{suite.get('version', 'v1')}")
    add(f"> 案例数：{suite.get('n_cases')}　反例：{suite.get('n_counterexamples')}")
    add(f"> 分布：{suite.get('by_capability')}")
    add("")
    add("**本报告不合并总分。** 不同能力测量的是不同东西，合成一个数字只会掩盖问题。")
    add("")

    by_layer = summary.get("by_layer") or {}
    if by_layer:
        add("## 0. 按正确性层归因")
        add("")
        add("| 正确性层 | 案例数 | 通过率 | 当前是否为门禁 |")
        add("|---|---|---|---|")
        label = {
            "input_accuracy": "输入正确性（信息真实/时间正确）",
            "processing_accuracy": "处理正确性（计算/引用）",
            "collaboration": "协作正确性（调用/传递）",
            "reasoning_quality": "推理质量（依据/逻辑）",
            "prediction_performance": "预测表现（与市场一致）",
        }
        for layer in ("input_accuracy", "processing_accuracy", "collaboration",
                      "reasoning_quality", "prediction_performance"):
            stats = by_layer.get(layer)
            if not stats:
                add(f"| {label[layer]} | **0（未测）** | — | — |")
                continue
            add(f"| {label[layer]} | {stats['n']} | {_pct(stats['pass_rate'])} | "
                f"{'是' if stats['is_gate'] else '否（仅记录）'} |")
        add("")
        add("> **当前阶段（系统能力建设期）的验收口径**：输入与处理正确性是硬门槛；"
            "预测表现只记录，不决定 Agent 是否合格。")
        add("> 一个 Agent 信息准确、流程完整，但没提高方向命中率，仍可以是合格的组件。")
        add("> 反过来，即使预测碰巧正确，只要引用了不存在的数据，就是不合格。")
        add("")
        add("> `协作正确性` 与 `推理质量` 两层目前**完全没有测量**："
            "前者需要第二个 Agent 参与同一条决策链，后者需要 Critic 类 Agent。"
            "这两行是空的，不是满分。")
        add("")

    add("## 1. 分层结果")
    add("")
    add("| 能力 | 层级 | 案例数 | 通过率 | dev | holdout | 反例通过率 |")
    add("|---|---|---|---|---|---|---|")
    level_of = {
        "event_extraction": 1,
        "market_state": 1,
        "metric_aggregation": 1,
        "direction_accuracy": 3,
    }
    for capability, stats in sorted(summary["by_capability"].items()):
        splits = stats["split_rates"]
        add(
            f"| {capability} | L{level_of.get(capability, '?')} | {stats['n']} | "
            f"{_pct(stats['pass_rate'])} | {_pct(splits.get('dev'))} | "
            f"{_pct(splits.get('holdout'))} | "
            f"{_pct(stats['counterexample_rate'])}（n={stats['counterexample_n']}） |"
        )
    add("")

    by_dir = summary.get("by_direction") or {}
    if by_dir:
        add("### 1.1 方向命中按判断方向拆分")
        add("")
        add("| 模型判断 | 案例数 | 命中率 |")
        add("|---|---|---|")
        for direction, stats in sorted(by_dir.items()):
            add(f"| {direction} | {stats['n']} | {_pct(stats['pass_rate'])} |")
        add("")
        add("> `flat` 的命中要求 |超额收益| ≤ 中性区间。5 日窗口下这个条件很少成立，"
            "所以 flat 的低命中率**更多反映区间设定，而不是判断能力**。"
            "要判断 flat 好坏，应看它是否真的「没有可利用方向」，而不是看它能否落进窄区间。")
        add("")

    add("## 2. 失败明细")
    add("")
    failures = summary["failures"]
    if not failures:
        add("无失败案例。")
    else:
        add("| 能力 | 案例 | 失败检查项 | 错误 |")
        add("|---|---|---|---|")
        for row in failures:
            failed_checks = [k for k, v in row["checks"].items() if not v]
            add(
                f"| {row['capability']} | {row['case_id']} | "
                f"{', '.join(failed_checks) or '—'} | {(row.get('error') or '—')[:60]} |"
            )
    add("")

    add("## 3. 覆盖情况")
    add("")
    add("| 项 | 值 |")
    add("|---|---|")
    add(f"| 反例数量 | {suite.get('n_counterexamples')} |")
    add(f"| 按层级 | {suite.get('by_level')} |")
    add(f"| 按切分 | {suite.get('by_split')} |")
    add("")
    add("> 反例（模型弃权、判断错误的事件）**必须留在评估集里**。"
        "只保留「有观点且正确」的案例，会让通过率变成自我表扬。")
    add("")

    add("## 4. V1 明确未覆盖")
    add("")
    add("| 缺口 | 影响 | 何时补 |")
    add("|---|---|---|")
    add("| **L2 协作能力** | 无法回答「多 Agent 是否产生增量」 | 有第二个 Agent 参与同一条决策链时 |")
    add("| **概率校准** | 只有方向命中，没有 Brier / 可靠性曲线 | H3-003 阶段 7（三概率落地后） |")
    add("| 扣费后收益 | 本评估只判方向，不判赚钱 | H3-003 阶段 9 |")
    add("| 样本量 | dev/holdout 各 ~15 条，通过率的置信区间很宽 | 扩样本后 |")
    add("")
    add("**因此本报告不能用来宣称「系统预测能力有多强」**，它只回答"
        "「每个 Agent 在自己领域内是否按契约可靠工作」。")
    add("")

    add("## 5. 解读纪律")
    add("")
    add("1. 通过率高 ≠ 判断准确。L1 测的是可靠性与可复核性。")
    add("2. holdout 只跑一次；若用它调过参数，它就变成 dev。")
    add("3. 反例通过率若显著低于整体，说明 Agent 只在「好判断」上可靠——"
        "这比整体通过率更有信息量。")
    add("4. 单个 Agent 的表现不能外推到系统整体，L3 才是系统层指标。")
    add("")
    return "\n".join(lines)
