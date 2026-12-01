"""Market Agent（v0）：判断市场整体状态。

这是**第三个 Agent**，它的存在意义不是「多一个能力」，而是**证伪契约**：
如果接入它需要改动 orchestrator 或改动 News/Quant，说明 v0 契约错了。

实现是确定性的（不调用 LLM）：从指数日线计算趋势、波动、回撤，
并用「只使用 as_of 之前数据」的滚动窗口估计 5 日上涨基率。

诚实标注：输出的是**历史基率**，不是模型校准过的概率，
因此 `calibration="uncalibrated"`，按契约不得进入决策。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, RootModel

from agents.contract import (
    AgentReport,
    AgentSpec,
    AgentTask,
    Evidence,
    Finding,
    PredictionClaim,
    register,
)
from quant import market
from quant.securities import INDEX_INSTRUMENT_ID
from store.timeutil import parse_ts

AGENT_NAME = "market"
AGENT_VERSION = "v0"
INDEX_CODE = market.INDEX_CODE
MIN_HISTORY = 120          # 计算需要的最少交易日
BASE_RATE_WINDOW = 250     # 基率估计窗口
FORWARD_DAYS = 5


class MarketConclusion(BaseModel):
    """Market Agent 的专业字段（契约允许各 Agent 自定义的部分）。"""

    model_config = ConfigDict(extra="forbid")

    regime: str = Field(description="risk_on / neutral / risk_off")
    index_code: str
    close: float
    ret_20d: float
    ret_60d: float
    ma20: float
    ma60: float
    vol_20d: float
    drawdown_60d: float
    base_rate_up_5d: float
    base_rate_samples: int


class EventMarketConclusion(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["event_snapshot"] = "event_snapshot"
    event_id: str
    news_run_id: str
    last_session: str
    stock: dict[str, float]
    index: dict[str, float]


class MarketReportConclusion(RootModel[MarketConclusion | EventMarketConclusion]):
    pass


@dataclass
class MarketState:
    conclusion: MarketConclusion
    bars_used: int
    as_of_date: str
    data_version: str | None = None


def _load_bars(as_of: str) -> "object":
    from data_layer.http import PoliteClient

    end = market.daily_data_end(as_of)
    beg = end - timedelta(days=720)
    with PoliteClient(min_interval=0.2) as client:
        bars = market.cached_daily(
            client, code=INDEX_CODE, beg=market.to_compact(beg), end=market.to_compact(end),
            secid_override=market.INDEX_SECID,
        )
    return bars[bars["date"] <= as_of[:10]].reset_index(drop=True)


def compute_state(as_of: str, bars=None) -> MarketState:
    frame = _load_bars(as_of) if bars is None else bars
    if len(frame) < MIN_HISTORY:
        raise ValueError(f"历史不足：需要至少 {MIN_HISTORY} 个交易日，实际 {len(frame)}")

    close = frame["close"].astype(float)
    latest = float(close.iloc[-1])

    def ret(days: int) -> float:
        return latest / float(close.iloc[-days - 1]) - 1

    ma20 = float(close.iloc[-20:].mean())
    ma60 = float(close.iloc[-60:].mean())
    vol_20d = float(close.pct_change().iloc[-20:].std() * (252 ** 0.5))
    high_60 = float(close.iloc[-60:].max())
    drawdown_60d = latest / high_60 - 1

    if ma20 > ma60 and ret(20) > 0:
        regime = "risk_on"
    elif ma20 < ma60 and ret(20) < 0:
        regime = "risk_off"
    else:
        regime = "neutral"

    # 基率：只使用 as_of 之前、且「5 日后仍在 as_of 之前」的样本，杜绝偷看未来
    window = close.iloc[-(BASE_RATE_WINDOW + FORWARD_DAYS):]
    forward = window.shift(-FORWARD_DAYS) / window - 1
    usable = forward.dropna().iloc[: BASE_RATE_WINDOW]
    base_rate = float((usable > 0).mean()) if len(usable) else 0.5

    return MarketState(
        conclusion=MarketConclusion(
            regime=regime,
            index_code=INDEX_CODE,
            close=latest,
            ret_20d=ret(20),
            ret_60d=ret(60),
            ma20=ma20,
            ma60=ma60,
            vol_20d=vol_20d,
            drawdown_60d=drawdown_60d,
            base_rate_up_5d=base_rate,
            base_rate_samples=int(len(usable)),
        ),
        bars_used=len(frame),
        as_of_date=str(frame["date"].iloc[-1]),
        data_version=market.market_data_version(frame),
    )


def build_report(task: AgentTask, state: MarketState) -> AgentReport:
    c = state.conclusion
    direction = "up" if c.base_rate_up_5d > 0.5 else ("down" if c.base_rate_up_5d < 0.5 else "up")
    p_down = 1.0 - c.base_rate_up_5d

    return AgentReport(
        task_id=task.task_id,
        agent_name=AGENT_NAME,
        agent_version=AGENT_VERSION,
        agent_kind="analyst",
        as_of=task.as_of,
        data_versions=[state.data_version or f"market-bars:{INDEX_CODE}:unknown"],
        findings=[
            Finding(
                key="trend_state", summary=f"趋势状态 {c.regime}", value=c.regime,
                structured={
                    "subject_hint": INDEX_INSTRUMENT_ID,
                    "predicate": "market_regime",
                    "unit": "none",
                    "time_window": "60d",
                    "measurement_basis": "ma20_vs_ma60_plus_ret20",
                    "evidence_indexes": [0],
                },
            ),
            Finding(
                key="ret_20d", summary=f"20 日收益 {c.ret_20d * 100:.2f}%", value=c.ret_20d,
                structured={
                    "subject_hint": INDEX_INSTRUMENT_ID,
                    "predicate": "price_return",
                    "value": c.ret_20d,
                    "unit": "ratio",
                    "time_window": "20d",
                    "measurement_basis": "close_to_close",
                    "evidence_indexes": [0],
                },
            ),
            Finding(
                key="ret_60d", summary=f"60 日收益 {c.ret_60d * 100:.2f}%", value=c.ret_60d,
                structured={
                    "subject_hint": INDEX_INSTRUMENT_ID,
                    "predicate": "price_return",
                    "value": c.ret_60d,
                    "unit": "ratio",
                    "time_window": "60d",
                    "measurement_basis": "close_to_close",
                    "evidence_indexes": [0],
                },
            ),
            Finding(
                key="volatility", summary=f"20 日年化波动 {c.vol_20d * 100:.1f}%", value=c.vol_20d,
                structured={
                    "subject_hint": INDEX_INSTRUMENT_ID,
                    "predicate": "volatility",
                    "value": c.vol_20d,
                    "unit": "ratio",
                    "time_window": "20d",
                    "measurement_basis": "close_pct_change_annualized",
                    "evidence_indexes": [0],
                },
            ),
            Finding(
                key="drawdown",
                summary=f"距 60 日高点 {c.drawdown_60d * 100:.2f}%",
                value=c.drawdown_60d,
                structured={
                    "subject_hint": INDEX_INSTRUMENT_ID,
                    "predicate": "drawdown",
                    "value": c.drawdown_60d,
                    "unit": "ratio",
                    "time_window": "60d",
                    "measurement_basis": "close_vs_60d_high",
                    "evidence_indexes": [0],
                },
            ),
        ],
        evidence=[
            Evidence(
                claim="指数最新收盘价",
                locator=f"index {INDEX_CODE} daily close, date={state.as_of_date}",
                value=c.close,
                source_url="https://quote.eastmoney.com",
                publish_date=state.as_of_date,
                quote_locatable=True,
            ),
            Evidence(
                claim=f"5 日上涨基率（{c.base_rate_samples} 个历史样本，仅用 as_of 之前数据）",
                locator=f"index {INDEX_CODE}, forward {FORWARD_DAYS}d, window<={state.as_of_date}",
                value=c.base_rate_up_5d,
                quote_locatable=True,
            ),
        ],
        uncertainty=[
            "基率是历史频率，未做模型校准，不能当作概率预测使用",
            "单指数代理全市场，未覆盖行业与风格差异",
            f"基率仅 {c.base_rate_samples} 个样本，估计误差较大",
        ],
        missing_information=["缺少市场宽度、成交额与资金流数据"],
        conclusion=c.model_dump(),
        predictions=[
            PredictionClaim(
                subject=INDEX_CODE,
                metric="index_up_5d",
                horizon_days=FORWARD_DAYS,
                direction=direction,
                p_up=c.base_rate_up_5d,
                p_flat=0.0,
                p_down=p_down,
                calibration="uncalibrated",
                falsification=[
                    f"若 {FORWARD_DAYS} 个交易日后指数收益 ≤ 0，则本预测错误",
                    "若以 as_of 为界的历史基率被重新计算后与本次不一致，则数据版本有问题",
                ],
            )
        ],
        self_confidence=None,
        metrics={"bars_used": float(state.bars_used)},
    )


def _event_report(task: AgentTask, event_id: str, run_id: str) -> AgentReport:
    from quant.market_snapshot import read_snapshot

    snapshot = read_snapshot(event_id, f"news:{run_id}")
    if snapshot is None:
        raise ValueError(f"公告 {event_id} 的新闻运行 {run_id} 尚无固定市场快照")
    cutoff = parse_ts(snapshot["information_cutoff_at"])
    if cutoff > parse_ts(task.as_of):
        raise ValueError("市场快照的信息截止晚于任务 as_of")
    captured_at = snapshot.get("captured_at")
    if not captured_at or parse_ts(captured_at) > parse_ts(task.as_of):
        raise ValueError("任务截止时间前没有已生成的市场快照")
    last_session = snapshot["last_eligible_session"]
    limit = min(snapshot["publication_date"], cutoff.date().isoformat())
    if last_session >= limit or any(
        bar["date"] > last_session
        for key in ("stock", "benchmark") for bar in snapshot[key]["bars"]
    ):
        raise ValueError("市场快照包含公告前截止点之后的行情")

    findings, evidence = [], []
    metrics = {}
    for key, prefix, label, subject in (
        ("stock", "stock", "个股", f"CN_STOCK_SSE_{snapshot['stock_code']}"),
        ("benchmark", "index", "上证指数", INDEX_INSTRUMENT_ID),
    ):
        series = snapshot[key]
        bars = series["bars"]
        for n in (5, 20):
            value = series["metrics"].get(f"return_{n}d")
            if value is None:
                continue
            start, end = bars[-n - 1]["date"], bars[-1]["date"]
            metric = f"{prefix}_return_{n}d"
            summary = f"公告前{label}近 {n} 个交易日涨跌 {value:+.2%}"
            metrics[metric] = value
            findings.append(Finding(
                key=metric, summary=summary, value=value,
                structured={"subject_hint": subject, "predicate": "price_return", "value": value,
                            "unit": "ratio", "measurement_basis": "close_to_close",
                            "time_window": f"{start}/{end}", "evidence_indexes": [len(evidence)]},
            ))
            evidence.append(Evidence(
                claim=summary, value=value, publish_date=end,
                locator=f"公告 {event_id} / 新闻运行 {run_id} / {key}.bars / {start}–{end} 收盘价",
            ))
        volume = series["metrics"].get("volume_5_vs_15")
        if volume is not None:
            metrics[f"{prefix}_volume_5_vs_15"] = volume
            summary = f"公告前{label}近 5 日均量为此前 15 日的 {volume:.2f} 倍"
            findings.append(Finding(key=f"{prefix}_volume_5_vs_15", summary=summary, value=volume))
            evidence.append(Evidence(claim=summary, value=volume, publish_date=bars[-1]["date"],
                                     locator=f"公告 {event_id} / 新闻运行 {run_id} / {key}.bars 成交量"))
    if not findings:
        raise ValueError("固定市场快照没有可复核的行情指标")
    fingerprint = hashlib.sha256(json.dumps(snapshot, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
    conclusion = EventMarketConclusion(
        event_id=event_id, news_run_id=run_id, last_session=last_session,
        stock=snapshot["stock"]["metrics"], index=snapshot["benchmark"]["metrics"],
    )
    return AgentReport(
        task_id=task.task_id, agent_name=AGENT_NAME, agent_version=AGENT_VERSION,
        agent_kind="evaluator", as_of=task.as_of, data_versions=[f"event-snapshot:{fingerprint}"],
        findings=findings, evidence=evidence, metrics=metrics, conclusion=conclusion.model_dump(),
        uncertainty=["快照仅包含公告前日线；尚未验证市场预期或情绪。"],
    )


def run_market(task: AgentTask) -> AgentReport:
    event_id = task.params.get("event_id")
    if event_id:
        run_id = task.params.get("news_run_id")
        if run_id is None:
            from store.db import connect
            from store.repo import latest_prediction_run

            db = task.params.get("db_path") or Path(__file__).resolve().parents[1] / "database" / "research.db"
            with connect(db) as conn:
                run_id = latest_prediction_run(conn, event_id, task.as_of)
        if run_id is None:
            raise ValueError(f"公告 {event_id} 在任务截止时间前没有可用新闻运行")
        return _event_report(task, event_id, run_id)
    state = compute_state(task.as_of)
    return build_report(task, state)


register(
    AgentSpec(
        name=AGENT_NAME,
        version=AGENT_VERSION,
        run=run_market,
        conclusion_schema=MarketReportConclusion,
        description="公告前固定市场快照；无事件时提供指数趋势、波动与历史基率",
    )
)
