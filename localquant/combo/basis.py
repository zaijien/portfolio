"""程序可确定的口径（program-derived basis）。

设计 §11 规定：模型声明的口径是低可信，程序优先用自己的口径推断。
但契约里没有「口径来源」字段（它是内部元数据），因此程序必须**自己知道**
某些口径——前提是这段计算确实由程序完成，口径是计算方式决定的，不是模型猜的。

这里登记的就是这种情形：
  market_agent 的收益用收盘价算 → close_to_close 是事实，不需要模型声明。
  news_agent 的合同金额来自公告原文 → 口径由原文决定，程序无从证明 → 不登记。

登记表的语义是「程序能证明」，不是「看起来合理」。加错条目等于把
agent_asserted 偷偷升级成 program_derived，所以每条都要能指出对应的计算代码。
"""

from __future__ import annotations

#: (agent_name, predicate) -> 程序可确定的口径
PROGRAM_DERIVED: dict[tuple[str, str], str] = {
    # quant/market 的收益一律由收盘价计算（agents/market_agent.py: ret()）
    ("market", "price_return"): "close_to_close",
    # 年化波动率由收盘价日收益标准差计算（compute_state: vol_20d）
    ("market", "volatility"): "close_pct_change_annualized",
    # 回撤由收盘价与 60 日高点比较（compute_state: drawdown_60d）
    ("market", "drawdown"): "close_vs_60d_high",
    # 趋势状态由 ma20 / ma60 与 20 日收益共同判定（compute_state: regime）
    ("market", "market_regime"): "ma20_vs_ma60_plus_ret20",
    # quant 的方向与收益同样由收盘价计算（quant_agent.direction_from_bars）
    ("quant", "price_return"): "close_to_close",
    ("quant", "market_direction"): "momentum_close_to_close",
}


def program_basis(agent_name: str | None, predicate: str | None) -> str | None:
    if not agent_name or not predicate:
        return None
    return PROGRAM_DERIVED.get((agent_name, predicate))
