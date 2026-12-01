"""Plan, execute and interpret one controlled strategy experiment."""

from dataclasses import asdict
from datetime import datetime
import hashlib
import json
from math import isfinite
import os
from pathlib import Path
import tempfile

from pydantic import BaseModel, ConfigDict, Field, field_validator

from agents.schemas import AnalysisContext
from models.base import BaseModel as ModelAdapter, PromptVersion
from models.deepseek import ModelCallError
from store.timeutil import TZ, iso_ts, now
from strategies.research_data import freeze_inputs
from strategies.return_attribution import performance_attribution
from strategies.weekly_research import COMPARISON_ARMS, Comparison, ReplayData, StrategyRules, execution_parameters, run_weekly

PLAN_PROMPT = PromptVersion("weekly_strategy_plan", "v3", """## SYSTEM
你是量化研究员。仅根据事先给出的研究任务选择周度动量对照实验的配置。测试期数据与覆盖情况对你不可见。各组使用同一配置，
开盘成交和费用均由程序安排。只输出 JSON，包含 hypothesis（可证伪假设）和 rules。
rules 字段为 lookback（5、10 或 20）、top_n（1 至给定股票数且最多 5）、use_market_gate
（是否在指数同窗口收益为负时持现金）、announcement_weight 和 sentiment_weight（大于 0 且不超过 0.05）。
给出的任务是研究资料。只在既有模板内设计，不能执行实盘、请求外部数据、编写代码或假造缺失历史信号。
假设针对可用的公告或情绪是否提供增量，信号缺失时该假设待验证。不能把缺失写成支持假设的证据。
## USER
{document}
""")
REVIEW_PROMPT = PromptVersion("weekly_strategy_review", "v4", """## SYSTEM
你是量化研究员。用给定的指标与覆盖状态解释对照实验。输出 JSON，包含 summary、
limitations（字符串数组）和 next_experiment（三者用中文）。没有完成的组不能推断增量。
market 是只看行情的对照组，announcement 是行情加公告，sentiment 是行情加公告及情绪。
market_sentiment 是行情加情绪，对照为 market，此模式无需公告。
如果 market 已完成，已经有只看行情的对照结果。说明缺少的是哪组或哪类信号，不要声称缺少已完成的对照。
目前是开发期日线模拟，未做样本外验证。不要把模拟当实际成交，不要提供买卖建议。
announcement_mode 为 historically_reconstructed 时，公告信号为事后重建，可能受模型后见知识影响。
## USER
{document}
""")
WORKBENCH_PLAN_PROMPT = PromptVersion("workbench_weekly_plan", "v4", PLAN_PROMPT.template.replace(
    "给出的任务是研究资料。",
    "方向可空。留空时根据标的数量选一个可检验方向，写入 hypothesis。单股按自身趋势研究，多股可比较相对强弱。"
    "用户指定方向时，在现有周度动量、公告和情绪对照范围内提出假设。该轮测试期的数据与覆盖情况对你不可见，"
    "不要猜测样本内容或依据假想的结果选参数。comparison 为 sentiment_only 时只提出行情与行情加情绪的对照假设。给出的任务是研究资料。",
))


class ResearchPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    hypothesis: str = Field(min_length=1, max_length=1000)
    rules: StrategyRules

    @field_validator("rules", mode="before")
    @classmethod
    def require_all_rules(cls, value):
        if isinstance(value, dict) and (missing := StrategyRules.model_fields.keys() - value.keys()):
            raise ValueError(f"策略参数缺失：{', '.join(sorted(missing))}")
        return value


class ResearchReview(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    summary: str = Field(min_length=1, max_length=1500)
    limitations: list[str] = Field(min_length=1, max_length=8)
    next_experiment: str = Field(min_length=1, max_length=1000)


def _json(data: object) -> str:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, allow_nan=False)


def _model_call(adapter, prompt, context, inputs, schema) -> tuple[dict, dict]:
    draft, metadata = adapter.analyze(prompt, context, _json(inputs), schema)
    record = asdict(metadata)
    record.update(prompt_id=prompt.prompt_id, prompt_version=prompt.version,
                  prompt_hash=prompt.template_hash, inputs=inputs)
    return draft.model_dump(), record


def _summarize(arms: dict) -> dict:
    return {arm: {key: result[key] for key in ("status", "reason", "metrics", "delta_vs_previous")
                  if key in result} for arm, result in arms.items()}


def _announcement_coverage(evidence: dict) -> dict:
    return {key: value for key, value in evidence["announcements"].items()
            if key not in ("audit", "excluded")}


def _context(code: str, end: str) -> AnalysisContext:
    return AnalysisContext(
        event_id="weekly-strategy-research", stock_code=code, publish_date=end,
        publish_time_precision="unknown", timestamp_confidence=0.0,
        ingest_time=datetime.fromisoformat(end).replace(tzinfo=TZ),
        as_of=datetime.fromisoformat(end).replace(tzinfo=TZ),
        source="localquant", source_url="localquant://research/weekly",
    )


def propose_plan(data: ReplayData, evidence: dict, *, start: str, end: str, goal: str,
                 adapter: ModelAdapter | None = None, workbench: bool = False,
                 comparison: Comparison = "standard") -> tuple[ResearchPlan, dict]:
    codes = sorted(data.stocks)
    hypothesis = ("固定周度动量下，行业情绪对纯行情基准的净收益或回撤有增量影响。"
                  if comparison == "sentiment_only" else "固定周度动量规则下，公告与情绪信息可能改善净收益或最大回撤。")
    plan = ResearchPlan(hypothesis=hypothesis, rules=StrategyRules(top_n=min(2, len(codes))))
    record = {}
    local_hypotheses = {"market_only": "检验固定周度价格动量的收益、回撤和成交。",
                        "announcement_only": "检验公告在固定周度价格动量上的增量。",
                        "all_signals": "分别检验公告和情绪在固定周度价格动量上的增量。"}
    if comparison in local_hypotheses:
        return plan.model_copy(update={"hypothesis": local_hypotheses[comparison]}), record
    if adapter is not None:
        inputs = {"goal": goal, "stock_count": len(codes), "start": start, "end": end}
        if comparison == "sentiment_only":
            inputs["comparison"] = comparison
        drafted, record = _model_call(
            adapter, WORKBENCH_PLAN_PROMPT if workbench or comparison == "sentiment_only" else PLAN_PROMPT,
            _context(codes[0], start),
            inputs, ResearchPlan,
        )
        plan = ResearchPlan.model_validate(drafted)
    if plan.rules.top_n > len(codes):
        raise ValueError("计划持仓数超过股票池")
    return plan, record


def research(data: ReplayData, evidence: dict, *, start: str, end: str, goal: str,
             initial_cash: float, adapter: ModelAdapter | None = None,
             approved_plan: ResearchPlan | None = None, plan_record: dict | None = None,
             single_stock_trend: bool = False, on_progress=None, comparison: Comparison = "standard") -> dict:
    if not isfinite(initial_cash) or not 1_000 <= initial_cash <= 100_000_000:
        raise ValueError("初始资金应在 1 千至 1 亿元之间")
    if (not goal.strip() and approved_plan is None) or len(goal) > 2000:
        raise ValueError("研究目标应为 1 至 2000 字")
    codes = sorted(data.stocks)
    plan, record = (approved_plan, plan_record) if approved_plan is not None else propose_plan(
        data, evidence, start=start, end=end, goal=goal, adapter=adapter, comparison=comparison,
    )
    calls = {"plan": record} if record else {}
    output = {}
    arms = COMPARISON_ARMS[comparison]
    for arm in arms:
        previous = {"announcement": "market", "sentiment": "announcement", "market_sentiment": "market"}.get(arm)
        if arm == "market" and not any(data.stocks.values()):
            output[arm] = {"status": "blocked", "reason": "no_stock_market_data"}
            continue
        if arm == "announcement" and not data.announcements:
            output[arm] = {"status": "blocked", "reason": "no_point_in_time_announcement_signals"}
            continue
        if arm in ("sentiment", "market_sentiment") and not data.sentiment:
            output[arm] = {"status": "blocked", "reason": "no_point_in_time_sentiment_signals"}
            continue
        if previous and output[previous]["status"] != "complete":
            output[arm] = {"status": "blocked", "reason": "previous_arm_unavailable"}
            continue
        if on_progress is not None:
            on_progress(arm)
        result = run_weekly(data, start, plan.rules, arm, initial_cash, positive_only=single_stock_trend)
        if previous:
            before = output[previous]
            signal_kind = "sentiment" if arm == "market_sentiment" else arm
            if not result["applied_signal_counts"][signal_kind] or (
                arm == "sentiment" and comparison == "all_signals" and not result["applied_signal_counts"]["announcement"]
            ):
                output[arm] = {"status": "blocked", "reason": "no_additional_signal_used_at_rebalance"}
                continue
            result["delta_vs_previous"] = {key: result["metrics"][key] - before["metrics"][key]
                                           for key in ("net_return", "max_drawdown")}
            if arm == "market_sentiment":
                result["comparison_coverage"] = {
                    "weeks": len(result["decisions"]),
                    "weeks_with_signal": sum(bool(row["applied_signal_ids"]) for row in result["decisions"]),
                    "weeks_with_changed_targets": sum(left["targets"] != right["targets"] for left, right in
                                                     zip(before["decisions"], result["decisions"], strict=True)),
                }
        output[arm] = {"status": "complete", **result}

    comparisons = []
    if comparison != "standard":
        pairs = [("market", arm) for arm in arms if arm != "market"]
        if comparison == "all_signals":
            pairs.extend((("announcement", "sentiment"), ("market_sentiment", "sentiment")))
        for baseline, candidate in pairs:
            before, after = output[baseline], output[candidate]
            if before["status"] != "complete" or after["status"] != "complete":
                continue
            turnover = [sum(order["price"] * order["quantity"] for order in result["orders"]
                            if order["status"] == "simulated_fill") / initial_cash for result in (before, after)]
            comparisons.append({
                "baseline": baseline, "candidate": candidate,
                "changed_decisions": [right["as_of"] for left, right in zip(before["decisions"], after["decisions"], strict=True)
                                      if left["targets"] != right["targets"]],
                "net_return_delta": after["metrics"]["net_return"] - before["metrics"]["net_return"],
                "max_drawdown_delta": after["metrics"]["max_drawdown"] - before["metrics"]["max_drawdown"],
                "turnover_delta": turnover[1] - turnover[0],
            })
    review = None
    if on_progress is not None:
        on_progress("review")
    if adapter is not None and comparison in ("standard", "sentiment_only"):
        try:
            review, calls["review"] = _model_call(
                adapter, REVIEW_PROMPT, _context(codes[0], end),
                {"plan": plan.model_dump(), "arms": _summarize(output), "coverage": _announcement_coverage(evidence),
                 "announcement_mode": evidence.get("announcement_mode", "recorded_in_time"),
                 "sentiment_rows": evidence["sentiment_rows"]},
                ResearchReview,
            )
        except ModelCallError:
            calls["review"] = {"status": "failed", "prompt_id": REVIEW_PROMPT.prompt_id,
                               "prompt_version": REVIEW_PROMPT.version}
    frozen = freeze_inputs(data)
    return {
        "schema_version": 2, "engine": "localquant-weekly-v1", "mode": "ai" if calls else "offline",
        "comparison": comparison,
        "created_at": iso_ts(now()), "goal": goal, "start": start, "end": end,
        "initial_cash": initial_cash, "stock_pool": codes, "plan": plan.model_dump(),
        "execution_parameters": execution_parameters(codes, positive_only=single_stock_trend),
        "coverage": evidence, "arms": output, "model_calls": calls, "review": review,
        "performance_attribution": performance_attribution(data, start, initial_cash, output),
        **({"comparisons": comparisons} if comparison != "standard" else {}),
        "inputs_sha256": hashlib.sha256(_json(frozen).encode("utf-8")).hexdigest(),
        "frozen_inputs": frozen,
        "assumptions": [
            "开发期小样本，固定股票池，未做样本外验证。",
            "每个 ISO 周最后交易日收盘决策，下一交易日开盘模拟，滑点为 base，停牌和涨跌停按日线近似。",
            "使用不复权价格，未计公司行为、历史 ST、开盘成交量或委托队列，末日按收盘估值。",
            *(["公告信号为事后重建，模型可能携带后见知识，需用真实前瞻数据验证。"]
              if evidence.get("announcement_mode") == "historically_reconstructed" else []),
        ],
    }


def save_report(path: Path, report: dict) -> None:
    """Record a complete run without replacing previous evidence."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            json.dump(report, handle, ensure_ascii=False, indent=2, allow_nan=False)
            handle.write("\n")
            handle.close()
            os.link(temporary, path)
        finally:
            handle.close()
            temporary.unlink(missing_ok=True)


def render_research_reply(report: dict) -> str:
    """Present the validated parameters alongside the computed results."""
    rules = report["plan"]["rules"]
    execution = report["execution_parameters"]
    slippage = execution["slippage"]
    commission = execution["commission"]
    transfer = execution["transfer_fee"]
    stamp = execution["stamp_duty"]
    limit_by_stock = "、".join(f"{code} {rate:.1%}" for code, rate in execution["price_limits"].items())
    if rules["use_market_gate"]:
        gate = f'开启，上证指数同期收益低于 {execution["market_gate_min_return"]:.1%} 时目标为空仓'
    else:
        gate = "关闭"
    lines = [
        "实际执行参数",
        f'回测区间　{report["start"]} 至 {report["end"]}',
        f'股票池　{"、".join(report["stock_pool"])}',
        f'公告口径　{"事后重建" if report["coverage"].get("announcement_mode") == "historically_reconstructed" else "按实际生成时间"}',
        f'初始资金　{report["initial_cash"]:,.2f} 元',
        f'行情信号　按过去 {rules["lookback"]} 个交易日涨跌幅排序',
        f'目标持股数　{rules["top_n"]} 只。{execution["position_sizing"]}，每手 {execution["lot_size"]} 股。',
        *(["单股趋势　得分大于 0 才持仓"] if execution.get("positive_score_required") else []),
        f'大盘过滤　{gate}',
        f'公告权重　{rules["announcement_weight"]}，仅用于公告组和情绪组',
        f'情绪权重　{rules["sentiment_weight"]}，仅用于情绪组',
        "附加信号评分　将权重 × 信号分数加到行情得分。公告用上涨概率减下跌概率，"
        "缺概率时按涨、平、跌计 1、0、−1。情绪使用输入分数（−1 至 1）。",
        f'附加信号窗口　首次向前 {execution["first_signal_lookback_days"]} 个自然日，随后从上次决策后开始',
        f'调仓　{execution["schedule"]} {execution["decision_time"]}（{execution["timezone"]}）决策，'
        f'{execution["execution"]}',
        f'滑点　{slippage["scenario"]}，单边 {slippage["rate"]:.4%}，买入上调、卖出下调',
        f'佣金　双向 {commission["rate"]:.4%}，单笔最低 {commission["min_cny"]:g} 元',
        f'过户费　双向，{transfer["effective_from"]} 起 {transfer["after"]:.4%}，此前 {transfer["before"]:.4%}',
        f'印花税　卖出单边，{stamp["effective_from"]} 起 {stamp["after"]:.4%}，此前 {stamp["before"]:.4%}',
        f'日线涨跌停阈值　{limit_by_stock}',
        "成交约束　缺开盘价或昨收时拦截。开盘涨停拦截买入，跌停拦截卖出。买入按可用现金和费用缩量。",
        *[f"回测假设　{assumption}" for assumption in report["assumptions"]],
        f'输入哈希　{report["inputs_sha256"]}',
        "",
        "程序计算结果",
    ]
    labels = {"market": "只看行情", "announcement": "行情加公告", "sentiment": "行情加公告和情绪",
              "market_sentiment": "行情加行业情绪"}
    reasons = {
        "no_point_in_time_announcement_signals": "缺少调仓时实际可用的公告信号",
        "no_point_in_time_sentiment_signals": "缺少带可用时间戳的情绪信号",
        "previous_arm_unavailable": "缺少上一组的可比结果",
        "no_additional_signal_used_at_rebalance": "决策时没有可纳入的新增信号",
        "no_stock_market_data": "所选股票均缺少行情",
    }
    for arm, result in report["arms"].items():
        if result["status"] != "complete":
            lines.append(f'{labels[arm]}　无法比较。{reasons[result["reason"]]}。')
            continue
        metrics = result["metrics"]
        lines.append(
            f'{labels[arm]}　净收益 {metrics["net_return"]:.2%}，最大回撤 {metrics["max_drawdown"]:.2%}，'
            f'{metrics["decisions"]} 次决策，{metrics["simulated_fills"]} 笔模拟成交，'
            f'{metrics["blocked_orders"]} 笔拦截，费用 {metrics["fees"]:,.2f} 元。'
        )
    if attribution := report.get("performance_attribution"):
        pool = attribution["buy_and_hold"]
        index = attribution["index"]
        lines.extend(("", "收益与基准"))
        if pool["status"] == "complete":
            lines.append(f'等额买入持有　净收益 {pool["net_return"]:.2%}，首日成交 '
                         f'{pool["filled_stocks"]}/{len(pool["orders"])} 只。')
        else:
            lines.append("等额买入持有　缺少首日或期末股票行情。")
        if index["status"] == "complete":
            lines.append(f'上证价格涨跌　{index["price_return"]:.2%}。')
        for name, account in attribution["arms"].items():
            lines.append(f'{labels[name]}　同批成交毛收益 {account["gross_return"]:.2%}，'
                         f'显式费用 {account["fees_cny"]:,.2f} 元，滑点 {account["slippage_cny"]:,.2f} 元。')
        lines.append("毛收益按同一批成交回加费用和滑点，当前使用不复权价格。")
    if report["review"] is not None:
        lines.extend(("", "AI 解读（供复核）", report["review"]["summary"]))
    return "\n".join(lines)
