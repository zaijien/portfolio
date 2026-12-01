"""Quant Agent（v0）：把已跑完的 H3 实验结果表达成统一报告。

这是**评估型** Agent（`agent_kind="evaluator"`）：它不预测市场，
它的产出本身就是对别人预测的检验结果。按契约，评估型必须给出可复核的 metrics，
但不强制产出 predictions。

实现完全离线：只读数据库，不发请求、不调模型。
"""

from __future__ import annotations

import statistics
from typing import Any

from pydantic import BaseModel, ConfigDict
from quant import market

from agents.contract import (
    AgentReport,
    AgentSpec,
    AgentTask,
    Evidence,
    Finding,
    register,
)
from store.db import connect
from store.timeutil import iso_ts, now
from pathlib import Path

AGENT_NAME = "quant"
AGENT_VERSION = "v0"
DB_PATH = Path(__file__).resolve().parent.parent / "database" / "research.db"


#: 动量方向的中性带：|收益| 小于该值视为 flat，不强行给方向
NEUTRAL_BAND = 0.01


def direction_from_bars(bars: Any, horizon: int) -> dict[str, float | str] | None:
    """用截至 as_of 的收盘价判断过去 horizon 个交易日的方向。

    这是**动量判断**，不是预测：它回答「这段时间价格往哪走」，
    与 News 对未来的方向判断冲突时，代表的是「已知走势」与「事件预期」不一致。
    数据不足直接返回 None——不猜。
    """
    if bars is None or len(bars) <= horizon:
        return None
    closes = [float(x) for x in bars["close"].tolist()]
    latest = closes[-1]
    past = closes[-1 - horizon]
    if past == 0:
        return None
    ret = latest / past - 1
    if ret > NEUTRAL_BAND:
        direction = "up"
    elif ret < -NEUTRAL_BAND:
        direction = "down"
    else:
        direction = "flat"
    return {"direction": direction, "return": ret, "close": latest}


def _direction_findings(
    judged: dict[str, float | str], *, instrument_id: str, horizon: int,
    evidence_index: int,
) -> list[Finding]:
    direction = str(judged["direction"])
    return [
        Finding(
            key="quant_direction",
            summary=f"过去 {horizon} 个交易日动量方向 {direction}",
            value=direction,
            tags=(
                ["positive"] if direction == "up"
                else ["negative"] if direction == "down"
                else []
            ),
            structured={
                "subject_hint": instrument_id,
                "predicate": "market_direction",
                "unit": "none",
                "time_window": f"{horizon}d",
                "measurement_basis": "momentum_close_to_close",
                "evidence_indexes": [evidence_index],
            },
        ),
        Finding(
            key="quant_return",
            summary=f"过去 {horizon} 个交易日收益 {float(judged['return']) * 100:.2f}%",
            value=float(judged["return"]),
            structured={
                "subject_hint": instrument_id,
                "predicate": "price_return",
                "value": float(judged["return"]),
                "unit": "ratio",
                "time_window": f"{horizon}d",
                "measurement_basis": "close_to_close",
                "evidence_indexes": [evidence_index],
            },
        ),
    ]


class QuantConclusion(BaseModel):
    model_config = ConfigDict(extra="forbid")

    experiment_id: str
    analysis_version: str
    n_predictions: int
    n_buy_signals: int
    n_outcomes: int
    n_judgments: int
    exec_rate: float | None
    median_excess_5d: float | None


def build_report(
    conn: Any,
    *,
    experiment_id: str | None,
    as_of: str,
    subject_instrument_id: str | None = None,
    horizon_days: int = 5,
    bars: Any = None,
    bars_error: str | None = None,
) -> AgentReport:
    if experiment_id is None:
        row = conn.execute(
            "SELECT experiment_id FROM experiment ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
        if row is None:
            raise ValueError("数据库中没有实验记录")
        experiment_id = row[0]

    exp = conn.execute(
        "SELECT * FROM experiment WHERE experiment_id = ?", (experiment_id,)
    ).fetchone()
    if exp is None:
        raise ValueError(f"找不到实验 {experiment_id}")
    exp = dict(exp)
    cfg = __import__("json").loads(exp["config_json"])
    analysis_version = cfg.get("analysis_version", "v1")

    pred = conn.execute(
        "SELECT COUNT(*) AS n, SUM(CASE WHEN trading_action = 'buy' THEN 1 ELSE 0 END) AS buys "
        "FROM prediction WHERE analysis_version = ?",
        (analysis_version,),
    ).fetchone()
    n_predictions = int(pred["n"] or 0)
    n_buys = int(pred["buys"] or 0)

    outcomes = conn.execute(
        "SELECT status FROM outcome WHERE experiment_id = ? AND deferral_policy = 'none' "
        "AND slippage_scenario = 'base'",
        (experiment_id,),
    ).fetchall()
    n_outcomes = len(outcomes)
    filled = sum(1 for r in outcomes if r["status"] == "filled")
    exec_rate = (filled / n_outcomes) if n_outcomes else None

    judgments = conn.execute(
        "SELECT excess_return FROM judgment WHERE experiment_id = ? AND holding_days = 5 "
        "AND excess_return IS NOT NULL",
        (experiment_id,),
    ).fetchall()
    values = [float(r["excess_return"]) for r in judgments]
    median_excess = statistics.median(values) if values else None

    metrics: dict[str, float] = {
        "n_predictions": float(n_predictions),
        "n_buy_signals": float(n_buys),
        "n_outcomes": float(n_outcomes),
        "n_judgments": float(len(values)),
    }
    if exec_rate is not None:
        metrics["exec_rate"] = exec_rate
    if median_excess is not None:
        metrics["median_excess_5d"] = median_excess

    findings = [
        Finding(key="experiment", summary=f"实验 {experiment_id}", value=experiment_id),
        Finding(
            key="signals",
            summary=f"{n_predictions} 条预测中 {n_buys} 条买入信号",
            value=float(n_buys),
        ),
        Finding(
            key="executability",
            summary=(
                f"基准口径成交 {filled}/{n_outcomes}"
                if n_outcomes
                else "无买入信号，可执行性无法评估"
            ),
            value=exec_rate,
        ),
        Finding(
            key="judgment_5d",
            summary=(
                f"5 日超额收益中位 {median_excess * 100:.2f}%"
                if median_excess is not None
                else "无判断收益记录"
            ),
            value=median_excess,
        ),
    ]

    evidence_items = [
        Evidence(
            claim="实验结果来自 experiment/outcome/judgment 三张表",
            locator=f"experiment_id={experiment_id}, config_hash={exp['config_hash']}",
            value=float(n_outcomes),
            quote_locatable=True,
            publish_date=as_of[:10],
        ),
        Evidence(
            claim="判断收益样本数（5 日持有）",
            locator=f"judgment where experiment_id={experiment_id} and holding_days=5",
            value=float(len(values)),
            quote_locatable=True,
            publish_date=as_of[:10],
        ),
    ]

    missing = ["无可验证的实际成交数据", "无成本标定的冲击成本估计"]

    # 有明确标的时才给方向判断；数据不足就不给结论
    if subject_instrument_id:
        judged = direction_from_bars(bars, horizon_days)
        if judged is None:
            missing.append(f"缺少 {subject_instrument_id} 的足够行情，无法判断方向")
            if bars_error:
                missing.append(f"行情读取失败: {bars_error}")
        else:
            evidence_index = len(evidence_items)
            evidence_items.append(
                Evidence(
                    claim=f"{subject_instrument_id} 截至 {as_of[:10]} 的收盘价与 {horizon_days} 日收益",
                    locator=(
                        f"instrument={subject_instrument_id}, horizon={horizon_days}d, "
                        f"basis=close_to_close, as_of={as_of[:10]}"
                    ),
                    value=float(judged["close"]),
                    source_url="https://quote.eastmoney.com",
                    publish_date=as_of[:10],
                    quote_locatable=True,
                )
            )
            findings.extend(
                _direction_findings(
                    judged,
                    instrument_id=subject_instrument_id,
                    horizon=horizon_days,
                    evidence_index=evidence_index,
                )
            )

    return AgentReport(
        task_id=f"quant-{experiment_id}",
        agent_name=AGENT_NAME,
        agent_version=AGENT_VERSION,
        agent_kind="evaluator",
        as_of=as_of,
        data_versions=[exp["data_version"]] + (
            [market.market_data_version(bars) or "market-bars:unknown"] if bars is not None else []
        ),
        findings=findings,
        evidence=evidence_items,
        uncertainty=[
            "指标由历史实验聚合而来，样本量小，不能外推",
            "可执行性仅为理论值，缺少盘口数据，无法验证真实成交",
        ],
        missing_information=missing,
        conclusion=QuantConclusion(
            experiment_id=experiment_id,
            analysis_version=analysis_version,
            n_predictions=n_predictions,
            n_buy_signals=n_buys,
            n_outcomes=n_outcomes,
            n_judgments=len(values),
            exec_rate=exec_rate,
            median_excess_5d=median_excess,
        ).model_dump(),
        predictions=[],
        self_confidence=None,
        metrics=metrics,
    )


def _load_bars(conn: Any, instrument_id: str, as_of: str, horizon: int) -> tuple[Any, str | None]:
    """按**内部身份**取行情：用 security.provider_symbols 里的供应商符号，不猜代码。"""
    import datetime as _dt

    row = conn.execute(
        "SELECT provider_symbols FROM security WHERE instrument_id = ?", (instrument_id,)
    ).fetchone()
    if row is None:
        return None, f"security 未登记 {instrument_id}"
    symbols = __import__("json").loads(row["provider_symbols"] or "{}")
    secid = symbols.get("eastmoney")
    if not secid:
        return None, f"{instrument_id} 缺少 eastmoney 符号"

    end = market.daily_data_end(as_of)
    beg = end - _dt.timedelta(days=180)
    try:
        from data_layer.http import PoliteClient

        with PoliteClient(min_interval=0.2) as client:
            bars = market.cached_daily(
                client, code=secid.split(".")[-1], beg=market.to_compact(beg),
                end=market.to_compact(end), secid_override=secid,
            )
    except Exception as exc:  # noqa: BLE001 - 行情失败不应让整个 Agent 崩
        return None, f"{type(exc).__name__}: {exc}"[:160]
    bars = bars[bars["date"] <= as_of[:10]].reset_index(drop=True)
    return bars, None


def run_quant(task: AgentTask) -> AgentReport:
    db_path = task.params.get("db_path") or DB_PATH
    conn = connect(db_path)
    try:
        subject = task.params.get("subject_instrument_id")
        horizon = int(task.params.get("horizon_days") or 5)
        bars, error = (None, None)
        if subject:
            bars, error = _load_bars(conn, subject, task.as_of, horizon)
        return build_report(
            conn,
            experiment_id=task.params.get("experiment_id"),
            as_of=task.as_of,
            subject_instrument_id=subject,
            horizon_days=horizon,
            bars=bars,
            bars_error=error,
        )
    finally:
        conn.close()


register(
    AgentSpec(
        name=AGENT_NAME,
        version=AGENT_VERSION,
        run=run_quant,
        conclusion_schema=QuantConclusion,
        description="H3 实验结果汇总（评估型：不预测，只报指标）",
    )
)
