"""单条公告分析报告（V1-A 的可复盘产物）。

报告要能回答：模型看到了什么、依据什么、不确定什么、花了多少、能不能复现。
任何一项缺失，这份报告就不能用来复盘。
"""

from __future__ import annotations

from typing import Any

from agents.news_agent import AnalysisOutcome


def render(outcome: AnalysisOutcome) -> str:
    ev = outcome.event
    a = outcome.analysis
    r = outcome.response
    ctx = outcome.context

    lines: list[str] = []
    add = lines.append

    add(f"# 公告分析报告 {ev['event_id']}")
    add("")
    add(f"> 股票：{ev['stock_code']}　类型：{ev['event_type']}　发布日期：{ev['publish_date']}")
    add(f"> 模型：`{r.model_id}`　Prompt：`{outcome.prompt.prompt_id}.{outcome.prompt.version}`")
    add(f"> 数据版本：`{outcome.data_version}`　run：`{outcome.run_id}`　prediction：`{outcome.prediction_id}`")
    add(f"> 生成时间：{ctx.as_of.isoformat(timespec='seconds')}")
    add("")
    add("**本报告只记录模型对单条公告的判断，不含任何收益验证。**")
    add("")

    add("## 1. 输入")
    add("")
    add("| 项 | 值 |")
    add("|---|---|")
    add(f"| 公告标题 | {ev.get('event_type')} / {ev['source']} |")
    add(f"| 原文 | `{ev['raw_path']}` |")
    add(f"| 原文 SHA-256 | `{ev['raw_sha256'][:16]}…` |")
    add(f"| PDF 页数 | {outcome.extracted.pages_total} |")
    add(f"| 模型实际读到 | {outcome.extracted.coverage}，{outcome.extracted.chars} 字 |")
    add(f"| 是否截断 | {'是（模型未读全文）' if outcome.extracted.truncated else '否'} |")
    add(f"| 发布时间精度 | {ctx.publish_time_precision}（置信度 {ctx.timestamp_confidence}） |")
    add("")
    if ctx.publish_time is None:
        add("> 该公告只有日期、没有时刻。模型知道「哪天发布」，但**不知道具体几点**，"
            "因此任何涉及盘中时点的推断都不成立。")
        add("")

    add("## 2. 结论")
    add("")
    add("| 项 | 值 |")
    add("|---|---|")
    add(f"| 事件类型 | {a.event_type} |")
    if hasattr(a, "market_direction"):
        add(f"| 市场方向 | **{a.market_direction}** |")
        add(f"| 交易动作 | **{a.trading_action}** |")
        add(f"| 动作依据 | {a.action_reason} |")
    else:
        add(f"| 方向 | **{a.direction}** |")
    add(f"| 上涨概率 p_up | {a.p_up} |")
    add(f"| 置信度 | {a.confidence} |")
    add(f"| 影响量级 | {a.magnitude} |")
    add(f"| 影响窗口 | {a.horizon_days} 个交易日 |")
    add(f"| 信息是否充分 | {a.info_sufficiency} |")
    add("")

    add("## 3. 证据（逐条经程序定位校验）")
    add("")
    add("| # | 论断 | 原文摘录 | 位置 | 定位 |")
    add("|---|---|---|---|---|")
    for i, e in enumerate(a.evidence, start=1):
        quote = e.quote.replace("|", "／").replace("\n", " ")
        add(
            f"| {i} | {e.claim.replace('|', '／')} | {quote[:60]} | {e.locator} | "
            f"{'✓' if e.quote_locatable else '✗'} |"
        )
    add("")
    add(f"- 可定位：{outcome.locatable_count}/{outcome.evidence_total}")
    add(f"- 模型尝试次数：{r.attempts}" + ("（发生过一次以上的纠正重试）" if r.attempts > 1 else ""))
    add("")

    add("## 4. 不确定性")
    add("")
    for u in a.uncertainty:
        add(f"- {u}")
    add("")
    if a.needs_more_info:
        add("模型认为还缺的信息：")
        add("")
        for n in a.needs_more_info:
            add(f"- {n}")
        add("")

    add("## 5. 调用记录")
    add("")
    add("| 项 | 值 |")
    add("|---|---|")
    add(f"| 输入 token | {r.tokens_in} |")
    add(f"| 输出 token | {r.tokens_out} |")
    add(f"| 其中推理 token | {r.reasoning_tokens if r.reasoning_tokens is not None else '未提供'} |")
    if r.cost_usd is None:
        add("| 成本 | **未配置单价，无法计算**（见 config/settings.yaml 的 llm.pricing） |")
    else:
        add(f"| 成本 | ${r.cost_usd:.6f} |")
    add(f"| 延迟 | {r.latency_ms} ms |")
    add(f"| 缓存命中 | {'是' if r.cache_hit else '否'} |")
    add("")

    add("## 6. 复现条件")
    add("")
    add("要重跑得到同样结论，需要同时满足：")
    add("")
    add(f"1. 同一原文（SHA-256 `{ev['raw_sha256'][:16]}…`）；")
    add(f"2. 同一 prompt：`{outcome.prompt.prompt_id}.{outcome.prompt.version}`"
        f"（hash `{outcome.prompt.template_hash[:12]}…`）；")
    add(f"3. 同一模型 `{r.model_id}`；")
    add(f"4. 同一数据版本 `{outcome.data_version}`。")
    add("")
    add("> 模型输出存在非确定性，以上条件保证的是「可追溯」，不是「逐字节复现」。")
    add("")
    return "\n".join(lines)
