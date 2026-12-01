"""H3 报告渲染。

报告的第一责任是**不夸大**：日线只能给出理论可执行率，
任何「已验证成交」的说法都必须被挡在门外。
"""

from __future__ import annotations

import statistics
from collections import Counter
from typing import Any


def _pct(a: int, b: int) -> str:
    return f"{a}/{b}（{a / b * 100:.0f}%）" if b else "0/0"


def _fmt(x: float | None, digits: int = 4) -> str:
    if x is None:
        return "—"
    return f"{x * 100:.{digits - 2}f}%"


def _median(values: list[float]) -> float | None:
    return statistics.median(values) if values else None


def render(result: dict[str, Any]) -> str:
    outcomes: list[dict[str, Any]] = result["outcomes"]
    signals: list[dict[str, Any]] = result["signals"]
    non_buy: list[dict[str, Any]] = result["non_buy"]
    names: dict[str, str] = result["stock_names"]

    def subset(**kw: Any) -> list[dict[str, Any]]:
        out = outcomes
        for key, value in kw.items():
            out = [o for o in out if o.get(key) == value]
        return out

    lines: list[str] = []
    add = lines.append

    add("# H3 交易可行性基线报告")
    add("")
    add(f"> 实验：`{result['experiment_id']}`　配置指纹：`{result['config_hash']}`")
    add(f"> 交易日历：{result['calendar'][0]} ~ {result['calendar'][1]}（{result['calendar'][2]} 个交易日）")
    add(f"> 模拟结果行数：{result['n_outcomes']}（入库 {result['n_inserted']}）")
    add("")
    add("**本报告回答的是「信号能不能买进去」，不是「能不能赚钱」。**")
    add("收益率只作为次要观察，不得据此宣称策略有效。")
    add("")

    # 1 ------------------------------------------------------------------
    add("## 1. 样本")
    add("")
    add("| 项 | 值 |")
    add("|---|---|")
    add(f"| 预测总数 | {result['n_predictions']} |")
    add(f"| 买入信号（direction=up） | **{result['n_signals']}** |")
    add(f"| 非买入信号 | {result['n_non_buy']}（flat=弃权；down 在 A 股无对应可执行买入动作） |")
    add(f"| **可执行信号占比** | **{_pct(result['n_signals'], result['n_predictions'])}** |")
    add(f"| 买入信号涉及的不同股票数 | {len({s['stock_code'] for s in signals})} |")
    add(f"| 买入信号对应的不同事件数 | {len({s['event_id'] for s in signals})} |")
    add("")
    add("> 这一行比后面的可执行率更值得注意：模型在四分之三的公告上不给出可执行方向。"
        "一个大部分时间弃权的信号源，其价值取决于「弃权是否恰当地避开了无信息事件」，"
        "而不是取决于它在少数表态上的准确率。")
    add("")
    if len({s['event_id'] for s in signals}) != len(signals):
        add("> 注意：存在同一事件被分析两次的情况（缓存修复前重复调用），"
            "因此「信号数」略多于「事件数」。H3 以预测为单位计数，不做去重，"
            "但解释比例时需记住这一点。")
        add("")
    type_dist = Counter(s.get("event_type") for s in signals)
    prec_dist = Counter(s.get("publish_time_precision") for s in signals)
    add(f"- 买入信号事件类型：{dict(type_dist)}")
    add(f"- 买入信号时间精度：{dict(prec_dist)}")
    add("")
    if non_buy:
        add("> 被排除在买入分母之外的信号：" + "；".join(
            f"{n['stock_code']} {n['direction']}" for n in non_buy
        ))
        add("> 其中 `flat` 是弃权，`down` 需要做空才能兑现——两者都不计入可执行率的分母，"
            "但也**不当作失败**，它们只是不同性质的样本。")
        add("")

    # 2 ------------------------------------------------------------------
    add("## 2. 四种入场窗口的理论可执行率（基准：不顺延，滑点 base）")
    add("")
    add("| 入场窗口 | 应成交 | 实际成交 | 可执行率 | 主要未成交原因 |")
    add("|---|---|---|---|---|")
    for window in ("T1_open", "T1_close", "T2_open", "T3_open"):
        rows = subset(entry_window=window, deferral_policy="none", slippage_scenario="base")
        filled = [r for r in rows if r["status"] == "filled"]
        reasons = Counter(r["status_reason"] for r in rows if r["status"] != "filled")
        main = "、".join(f"{k}×{v}" for k, v in reasons.most_common(2)) or "—"
        add(f"| {window} | {len(rows)} | {len(filled)} | {_pct(len(filled), len(rows))} | {main} |")
    add("")
    add("> 每个窗口的「应成交」= 买入信号数 × 持有期数（1/3/5），"
        "同一信号在不同持有期下入场时点相同，故各行数字一致不代表重复计数。")
    add("")

    # 3 ------------------------------------------------------------------
    add("## 3. 未成交原因分布（基准）")
    add("")
    reason_counter = Counter(
        r["status_reason"] for r in outcomes
        if r["status"] != "filled" and r["deferral_policy"] == "none"
    )
    if reason_counter:
        add("| 原因 | 次数 |")
        add("|---|---|")
        for reason, count in reason_counter.most_common():
            add(f"| {reason} | {count} |")
    else:
        add("无未成交记录。")
    add("")
    add("> 未成交样本全部保留在分母里。把失败信号删掉会让可执行率虚高——"
        "这正是 H3 要防的第一件事。")
    add("")

    # 4 ------------------------------------------------------------------
    add("## 4. 顺延的效果（敏感性实验）")
    add("")
    add("| 入场窗口 | 不顺延 | 允许顺延 1 日 | 差值 |")
    add("|---|---|---|---|")
    for window in ("T1_open", "T1_close", "T2_open", "T3_open"):
        a = subset(entry_window=window, deferral_policy="none", slippage_scenario="base")
        b = subset(entry_window=window, deferral_policy="one_day", slippage_scenario="base")
        fa = len([r for r in a if r["status"] == "filled"])
        fb = len([r for r in b if r["status"] == "filled"])
        add(f"| {window} | {_pct(fa, len(a))} | {_pct(fb, len(b))} | +{fb - fa} 笔 |")
    add("")
    add("> 基准实验**不允许顺延**：无限顺延会把 T+1 的信号悄悄换成另一天的信号，"
        "等于换了策略。顺延只用于观察「如果多等一天能多买到多少」，不作为主结论。")
    add("")

    # 5 ------------------------------------------------------------------
    add("## 5. 延迟入场造成的价格变化")
    add("")
    add("同一信号在各窗口的成交价（base 滑点、不顺延、持有 1 日）：")
    add("")
    add("| 窗口 | 成交笔数 | 均价 | 相对 T1 开盘的中位变化 |")
    add("|---|---|---|---|")
    t1 = {
        r["prediction_id"]: r["entry_price"]
        for r in subset(entry_window="T1_open", holding_days=1, slippage_scenario="base",
                        deferral_policy="none")
        if r["status"] == "filled"
    }
    for window in ("T1_open", "T1_close", "T2_open", "T3_open"):
        rows = [r for r in subset(entry_window=window, holding_days=1,
                                  slippage_scenario="base", deferral_policy="none")
                if r["status"] == "filled"]
        prices = [r["entry_price"] for r in rows]
        deltas = [
            (r["entry_price"] / t1[r["prediction_id"]] - 1)
            for r in rows if r["prediction_id"] in t1
        ]
        # 没有成交样本时不能求均值：写明「无」而不是崩掉整份报告
        mean_price = f"{statistics.mean(prices):.2f}" if prices else "—"
        add(f"| {window} | {len(rows)} | {mean_price} | {_fmt(_median(deltas))} |")
    add("")
    add("> 样本极少（个位数），这里的价格变化只能当**量级参考**，不构成统计结论。")
    add("")

    # 6 ------------------------------------------------------------------
    add("## 6. 持有窗口结果（base 滑点、不顺延）")
    add("")
    add("| 窗口 | 持有 1 日 | 持有 3 日 | 持有 5 日 |")
    add("|---|---|---|---|")
    for window in ("T1_open", "T1_close", "T2_open", "T3_open"):
        cells = []
        for holding in (1, 3, 5):
            rows = [r for r in subset(entry_window=window, holding_days=holding,
                                      slippage_scenario="base", deferral_policy="none")
                    if r["status"] == "filled" and r["net_return"] is not None]
            cells.append(f"{_fmt(_median([r['net_return'] for r in rows]))}（n={len(rows)}）")
        add(f"| {window} | {cells[0]} | {cells[1]} | {cells[2]} |")
    add("")
    add("> 中位数，含全部费用。样本量 n 极小，任何单个数字都可能是噪声。")
    add("")

    # 7 ------------------------------------------------------------------
    add("## 7. 滑点敏感性（T1_open、持有 1 日、不顺延）")
    add("")
    add("| 滑点场景 | 单边滑点 | 成交笔数 | 净收益中位数 | 毛利中位数 |")
    add("|---|---|---|---|---|")
    for scenario, rate in (("low", "0.05%"), ("base", "0.10%"), ("high", "0.20%")):
        rows = [r for r in subset(entry_window="T1_open", holding_days=1,
                                  slippage_scenario=scenario, deferral_policy="none")
                if r["status"] == "filled" and r["net_return"] is not None]
        add(f"| {scenario} | {rate} | {len(rows)} | "
            f"{_fmt(_median([r['net_return'] for r in rows]))} | "
            f"{_fmt(_median([r['gross_return'] for r in rows]))} |")
    add("")
    add("> 若某场景下有收益、换一个场景就消失，说明结论完全由成本假设驱动，实际可行性存疑。")
    add("")

    # 8 ------------------------------------------------------------------
    add("## 8. 理论可执行率 vs 实际成交可验证率")
    add("")
    base_rows = subset(deferral_policy="none", slippage_scenario="base")
    filled = [r for r in base_rows if r["status"] == "filled"]
    touched = [r for r in filled if r.get("limit_touched")]
    add("| 指标 | 值 | 说明 |")
    add("|---|---|---|")
    add(f"| 理论可执行率 | {_pct(len(filled), len(base_rows))} | 用日线 + 规则推断，**这是本报告能给的唯一结论** |")
    add(f"| 实际成交可验证率 | **无法计算** | 需要盘口/逐笔数据；本项目当前不具备 |")
    add(f"| 入场日曾触及涨停（开板不可知） | {_pct(len(touched), len(filled))} | 这些笔的成交在真实排队中可能失败 |")
    add("")
    add(f"> 「{len(filled)}/{len(base_rows)}」不是 {len(base_rows)} 次独立机会："
        f"{len(base_rows)} 行 = {result['n_signals']} 个信号 × 4 个入场窗口 × 3 个持有期。"
        "同一信号在不同持有期下入场时点相同，因此可执行率应按「信号 × 窗口」计数，而不是行数。")
    add("")
    add("> **日线不能证明真实成交。**开盘集合竞价的排队、涨停封单厚度、盘中开板时间，"
        "日线 OHLCV 都无法还原。因此上面的数字一律是「理论可执行率」，"
        "把它写成「已验证可成交」是错的。")
    add("")

    # 9 ------------------------------------------------------------------
    add("## 9. 限制与不确定性")
    add("")
    add(f"- 买入信号仅 **{result['n_signals']}** 个。这个规模只能验证链路与发现问题，"
        "不能支撑任何比例估计；文中所有百分比的信赖区间都非常宽。")
    add("- 每个信号只有一次判断，未测同一模型重复方差（ADR-003 §4），"
        "无法区分信号与模型噪声。")
    add("- ST 状态用当前名称近似，无历史 ST 区间；新股无涨跌幅限制的规则未处理。")
    add("- 佣金假设为全包（已含经手费与证管费），未单列规费；这是假设不是事实。")
    add("- 费用按历史日期分段，但滑点只有固定档位，没有用成交额标定真实冲击成本。")
    add("- 未做基准调整后的统计检验（样本量不足，做检验只会产生假显著）。")
    add("")

    # 10 -----------------------------------------------------------------
    add("## 10. 是否具备进入下一阶段的条件")
    add("")
    can = result["n_signals"] >= 1 and len(filled) >= 1
    if can:
        add("**就「实验链路」而言：具备。** 信号已经能进入模拟并产出可复现的 outcome 记录。")
        add("")
        add("**就「结论强度」而言：不具备。** 当前样本量不足以对可执行率给出可信估计，"
            "更不足以判断任何策略的收益。")
        add("")
        add("建议的下一步不是直接做策略，而是：")
        add("")
        add("1. 扩大事件样本（当前 20 条，其中买入信号 5 个），使可执行率的估计有意义；")
        add("2. 补齐历史 ST 区间与新股规则，减少涨跌停价的计算误差；")
        add("3. 若要认真评估「实际成交可验证率」，需要引入盘口或逐笔数据——"
            "在此之前所有结论都停留在理论层。")
    else:
        add("**不具备。** 没有任何信号能够完成完整的买卖流程，需先排查数据与规则问题。")
    add("")
    return "\n".join(lines)
