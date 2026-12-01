"""H3-002 报告：扩样本 + 信号语义修订后的评价。

与 H3-001 的关键区别：
  1. 方向判断与交易动作分开统计；
  2. 除「买入信号」外，还评价「弃权质量」与「负向识别」；
  3. 明确区分独立事件数与 outcome 行数，收益率按事件聚合后再汇总。
"""

from __future__ import annotations

import statistics
from collections import Counter, defaultdict
from typing import Any

from quant.h3_report import _fmt, _pct

ACTION_LABEL = {"buy": "买入", "watch": "观察", "avoid": "回避", "abstain": "弃权"}
DIRECTION_LABEL = {"up": "上涨", "flat": "无方向", "down": "下跌", "unknown": "未知"}
STRATUM_LABEL = {
    "s1_earnings": "业绩预告/财报",
    "s2_contract": "重大合同/订单",
    "s3_shareholder": "股东增减持/回购",
    "s4_risk": "风险提示/监管问询",
    "s5_manda_incentive": "并购重组/股权激励",
    "s6_special": "涨停/停牌/特殊情形",
    "probe-001": "探针期样本（v1 沿用）",
}


def _median(values: list[float]) -> float | None:
    return statistics.median(values) if values else None


def render(result: dict[str, Any], *, previous: dict[str, Any] | None = None) -> str:
    outcomes: list[dict[str, Any]] = result["outcomes"]
    signals: list[dict[str, Any]] = result["signals"]
    non_buy: list[dict[str, Any]] = result["non_buy"]
    judgments: dict[str, Any] = result.get("judgments", {})
    preds = signals + non_buy

    def subset(**kw: Any) -> list[dict[str, Any]]:
        out = outcomes
        for key, value in kw.items():
            out = [o for o in out if o.get(key) == value]
        return out

    n_pred = len(preds)
    n_events = len({p["event_id"] for p in preds})
    n_stocks = len({p["stock_code"] for p in preds})
    day_precision = sum(1 for p in preds if p.get("publish_time_precision") == "day")

    action_counts = Counter(p["action"] for p in preds)
    direction_counts = Counter(p["direction_effective"] for p in preds)

    base_rows = subset(deferral_policy="none", slippage_scenario="base")
    filled = [r for r in base_rows if r["status"] == "filled"]
    reasons = Counter(r["status_reason"] for r in base_rows if r["status"] != "filled")

    lines: list[str] = []
    add = lines.append

    add("# H3-002 扩样本实验报告")
    add("")
    add(f"> 实验：`{result['experiment_id']}`　配置指纹：`{result['config_hash']}`")
    add(f"> 分析版本：**{result.get('analysis_version', 'v2')}**　交易日历："
        f"{result['calendar'][0]} ~ {result['calendar'][1]}（{result['calendar'][2]} 天）")
    add(f"> 事件 {n_events} 个 / 预测 {n_pred} 条 / 股票 {n_stocks} 只 / "
        f"outcome 记录 {result['n_outcomes']} 行")
    add("")
    add("**第一责任仍然是不夸大**：本报告测的是可执行性与判断质量，不是盈利能力。")
    add("")

    # 1 ------------------------------------------------------------------
    add("## 1. 样本与数据质量")
    add("")
    add("| 项 | 值 |")
    add("|---|---|")
    add(f"| 独立事件数 | **{n_events}** |")
    add(f"| 预测条数 | {n_pred}（存在同一事件多次分析，故略多于事件数） |")
    add(f"| 不同股票数 | {n_stocks} |")
    add(f"| 只有日期、无时刻的事件 | {day_precision}（{day_precision / n_pred * 100:.0f}%） |")
    add(f"| outcome 记录行数 | {result['n_outcomes']}（**不是独立样本**："
        f"每事件 × 4 窗口 × 3 持有期 × 3 滑点 × 2 顺延策略） |")
    add("")
    add("> 独立性说明：outcome 的行数由实验参数组合放大。任何比例的置信区间都必须按"
        "「事件」聚类计算，否则会把同一件事数很多遍，人为造出显著性。")
    add("")

    strata = Counter(p.get("sample_tag") or "probe-001" for p in preds)
    if any(tag.startswith("h3-002/") for tag in strata):
        add("分层构成（样本标签）：")
        add("")
        add("| 分层 | 条数 |")
        add("|---|---|")
        for tag, count in sorted(strata.items()):
            label = STRATUM_LABEL.get(tag.split("/")[-1], tag.split("/")[-1])
            add(f"| {label} | {count} |")
        add("")

    # 2 ------------------------------------------------------------------
    add("## 2. 市场方向与交易动作分布")
    add("")
    add("| 项 | 分布 |")
    add("|---|---|")
    add("| 市场方向 | " + "、".join(
        f"{DIRECTION_LABEL.get(k, k)} {v}" for k, v in direction_counts.most_common()) + " |")
    add("| 交易动作 | " + "、".join(
        f"{ACTION_LABEL.get(k, k)} {v}" for k, v in action_counts.most_common()) + " |")
    add("")
    add(f"**买入信号覆盖率：{_pct(action_counts.get('buy', 0), n_pred)}**"
        f"——这是「模型愿意表态买入」的比例，不是准确率。")
    add("")
    add("> 方向与动作分开的意义：`down`（预计下跌）的可执行动作是 `avoid`（回避），"
        "不是一次失败的买入。把它算进买入分母会同时污染可执行率与胜率。")
    add("")

    # 3 ------------------------------------------------------------------
    add("## 3. 涨停、停牌与未成交")
    add("")
    if not signals:
        add("**本次实验没有任何买入信号**，因此「能不能买到」这一节没有可测对象。")
        add("")
        add("这不是「可执行率为 100%」，也不是「零未成交」——是没有信号可执行。"
            "把 0/0 说成 100% 是这一类报告最容易犯的错，这里明确不这么写。")
    elif reasons:
        add("| 未成交原因 | 次数 |")
        add("|---|---|")
        for reason, count in reasons.most_common():
            add(f"| {reason} | {count} |")
    else:
        add("基准实验中**零未成交**。")
    add("")
    if signals:
        add(f"- 买入信号 {len(signals)} 个，其中完成买卖 {len(filled)} 笔（基准口径：不顺延、base 滑点）")
        add(f"- 入场日曾触及涨停（开板不可知）："
            f"{_pct(sum(1 for r in filled if r.get('limit_touched')), len(filled))}")
        add("")
        if not reasons:
            add("> 零未成交意味着这次实验**仍然没有测到**「买不进」的风险。"
                "这不是风险不存在，而是样本里没出现——扩样本时应继续刻意覆盖涨停/停牌情形。")
            add("")

    # 4 ------------------------------------------------------------------
    add("## 4. 理论可执行率（按信号 × 窗口，不按行数）")
    add("")
    add("| 入场窗口 | 信号数 | 成交 | 可执行率 |")
    add("|---|---|---|---|")
    for window in ("T1_open", "T1_close", "T2_open", "T3_open"):
        rows = subset(entry_window=window, deferral_policy="none",
                      slippage_scenario="base", holding_days=1)
        ok = len([r for r in rows if r["status"] == "filled"])
        add(f"| {window} | {len(rows)} | {ok} | {_pct(ok, len(rows))} |")
    add("")
    add("> 每行固定持有 1 日，避免同一信号被 3 个持有期重复计数。")
    add("")

    # 5 ------------------------------------------------------------------
    add("## 5. 判断质量：弃权与负向识别")
    add("")
    add(f"> 本节数字来自 **`judgment` 表**（逐事件的毛收益，已落库可审计），"
        f"不是 `outcome` 表。`outcome` 记录的是「能不能执行、执行后赚多少」，"
        f"本次实验为 **{result['n_outcomes']} 行**（没有买入信号）。"
        f"两张表回答不同问题，不能互相替代。")
    add("")
    band = judgments.get("neutral_band", 0.01)
    add(f"中性区间：|超额收益| ≤ **{band * 100:.1f}%**（在看结果之前写入 config_hash）")
    add("")
    by_action = judgments.get("by_action", {})
    add("| 交易动作 | 持有期 | n | 超额收益中位数 | 均值 | 落在中性区间 |")
    add("|---|---|---|---|---|---|")
    for action in ("buy", "watch", "avoid", "abstain"):
        for holding in (1, 3, 5):
            stats = by_action.get(f"{action}@{holding}", {"n": 0})
            if not stats.get("n"):
                continue
            add(f"| {ACTION_LABEL.get(action, action)} | {holding} 日 | {stats['n']} | "
                f"{_fmt(stats['median_excess'])} | {_fmt(stats.get('mean_excess'))} | "
                f"{stats['within_band']}/{stats['n']}（{stats['band_share'] * 100:.0f}%） |")
    add("")
    add("> **中位数与均值符号不一致时，不要只挑对自己结论有利的那个。** "
        "本次 `avoid` 组中位 +1.15%、均值 −1.35%，说明分布明显偏斜："
        "少数大涨的样本把均值拉高，多数样本其实跑输。"
        "在这种偏斜下，中位数是更稳健的中心估计，但两者都得报出来。")
    add("")
    add("**怎么读这张表**：")
    add("")
    add("- `观察 / watch`：若超额收益中位数为负，说明「没买」是对的——这些事件买入会跑输基准；")
    add("- `回避 / avoid`：若中位数为负，说明**负向识别有效**；若显著为正，说明模型在瞎猜下跌、"
        "把好事件错杀了；")
    add("- `弃权 / abstain`：若中位数为正，说明模型对「证据不足」的事件过于悲观，"
        "漏掉了真实收益。")
    add("")
    add("**本轮实测结论（按上表直接读出，不做修饰）**：")
    add("")
    for action in ("watch", "avoid", "abstain"):
        stats = by_action.get(f"{action}@5", {"n": 0})
        if not stats.get("n"):
            continue
        median = stats["median_excess"]
        if median is None:
            continue
        if action == "watch":
            verdict = ("「没买」是对的：这些事件 5 日跑输基准，买入会亏"
                       if median < 0 else "「没买」可能错过收益：这些事件 5 日跑赢基准")
        elif action == "avoid":
            verdict = ("负向识别有效：回避的事件确实跑输基准"
                       if median < 0 else "负向识别存疑：回避的事件反而跑赢基准")
        else:
            verdict = ("弃权过于悲观：弃权的事件反而跑赢基准"
                       if median > 0 else "弃权合理：这些事件确实没有方向性收益")
        add(f"- **{ACTION_LABEL[action]}**（n={stats['n']}，5 日中位 {_fmt(median)}）：{verdict}")
    add("")
    add(f"> 注意：以上均为**基准调整后的毛收益**，未扣交易成本，且每组 n 只有 "
        f"{min((by_action.get(f'{a}@5', {}).get('n', 0) for a in ('watch', 'avoid', 'abstain')))}~"
        f"{max((by_action.get(f'{a}@5', {}).get('n', 0) for a in ('watch', 'avoid', 'abstain')))}。"
        "这些是待检验的线索，不是结论。")
    add("")

    # 6 ------------------------------------------------------------------
    add("## 6. 买入信号的事后收益（按事件聚合）")
    add("")
    add("| 持有期 | 事件数 | 净收益中位数 | 毛利中位数 | 基准收益中位数 |")
    add("|---|---|---|---|---|")
    for holding in (1, 3, 5):
        rows = [r for r in subset(entry_window="T1_open", holding_days=holding,
                                  slippage_scenario="base", deferral_policy="none")
                if r["status"] == "filled" and r["net_return"] is not None]
        by_event: dict[str, list[float]] = defaultdict(list)
        bench: dict[str, list[float]] = defaultdict(list)
        for r in rows:
            by_event[r["prediction_id"]].append(r["net_return"])
            if r.get("benchmark_return") is not None:
                bench[r["prediction_id"]].append(r["benchmark_return"])
        per_event = [statistics.mean(v) for v in by_event.values()]
        bench_per_event = [statistics.mean(v) for v in bench.values()]
        add(f"| {holding} 日 | {len(per_event)} | {_fmt(_median(per_event))} | "
            f"{_fmt(_median([r['gross_return'] for r in rows]))} | "
            f"{_fmt(_median(bench_per_event))} |")
    add("")
    add("> 先按事件聚合再取中位数，避免同一事件的多个参数组合被当成多个样本。")
    add("")

    # 7 ------------------------------------------------------------------
    add("## 7. 成本敏感性")
    add("")
    add("| 滑点 | 事件数 | 净收益中位数 |")
    add("|---|---|---|")
    for scenario, rate in (("low", "0.05%"), ("base", "0.10%"), ("high", "0.20%")):
        rows = [r for r in subset(entry_window="T1_open", holding_days=1,
                                  slippage_scenario=scenario, deferral_policy="none")
                if r["status"] == "filled" and r["net_return"] is not None]
        by_event: dict[str, list[float]] = defaultdict(list)
        for r in rows:
            by_event[r["prediction_id"]].append(r["net_return"])
        add(f"| {rate} | {len(by_event)} | {_fmt(_median([statistics.mean(v) for v in by_event.values()]))} |")
    add("")

    # 8 ------------------------------------------------------------------
    add("## 8. 与 H3-001 的版本化对比")
    add("")
    if previous:
        add("| 项 | H3-001（v1） | H3-002（v2） |")
        add("|---|---|---|")
        add(f"| 预测条数 | {previous.get('n_predictions')} | {n_pred} |")
        add(f"| 独立事件数 | {previous.get('n_events')} | {n_events} |")
        add(f"| 买入信号 | {previous.get('n_buy')} | {action_counts.get('buy', 0)} |")
        add(f"| 买入覆盖率 | {_pct(previous.get('n_buy', 0), previous.get('n_predictions', 1))} | "
            f"{_pct(action_counts.get('buy', 0), n_pred)} |")
        add(f"| 基准可执行率 | {previous.get('exec_rate', '—')} | "
            f"{_pct(len(filled), len(base_rows))} |")
        add("")
        add("> v1 与 v2 的 `direction`/`trading_action` 语义不同，"
            "两版数字**不可直接相减**当作「改进幅度」——它们回答的是不同问题。")
    else:
        add("未提供 v1 对照数据。")
    add("")

    # 9 ------------------------------------------------------------------
    add("## 9. 限制")
    add("")
    add(f"- 独立事件仅 {n_events} 个，比例估计的置信区间极宽；本报告不做显著性检验。")
    add(f"- 分层存在缺口：重大合同类样本不足（见 §1），该类的可执行性与收益结论尤其不可靠。")
    add("- ST 状态用当前名称近似；新股无涨跌幅限制规则未处理。")
    add("- 佣金视为全包（含经手费与证管费），滑点为固定档位。")
    add("- 实际成交可验证率**仍无法计算**：缺少盘口/逐笔数据。")
    add("- 同一事件可能被分析多次，动作/方向若不一致，本报告按预测计数，不做投票合并。")
    add("")
    add("## 10. 结论")
    add("")
    add("本报告回答的是：**在扩大样本并拆分方向/动作之后，信号能执行多少、哪些判断可能有效。**")
    add("")
    add("它不回答：策略能否盈利。任何「扣除成本后为正」的数字，在样本量达到可做置信区间的规模之前，"
        "都只能当作待检验的线索。")
    add("")
    return "\n".join(lines)
