"""评估集 V1：构建。

回答的问题只有一个：**加一个 Agent，到底改善了系统什么？**

三个层次（用户定义，不可互相替代）：

| 层 | 测什么 | V1 是否实现 |
|---|---|---|
| L1 专业能力 | 单个 Agent 在自己的领域是否可靠 | ✅ 三个 Agent 各一条 |
| L2 协作能力 | 多 Agent 合作是否产生增量 | ❌ V1 不做（只有一个 Agent 参与决策链） |
| L3 预测能力 | 方向、概率校准、扣费后表现 | ⚠️ 只做方向命中，概率校准待 H3-003 |

设计约束（全部落实到表结构与代码）：

1. `as_of` 强制：案例只允许使用该时刻之前的信息；
2. 反例必须显式标注，`is_counterexample=1`；
3. dev / holdout 按时间切分，边界留 purge；
4. 指标分开报，不合成总分。
"""

from __future__ import annotations

import json
import uuid
from datetime import date, timedelta
from typing import Any

from agents.taxonomy import ALLOWED_EVENT_TYPES
from store.timeutil import iso_ts, now

SUITE_VERSION = "v1"
SPLIT_BOUNDARY = "2025-07-01"
PURGE_DAYS = 7                     # 边界前后各 7 个自然日，近似 5 个交易日
NEUTRAL_BAND = 0.01                # 与 H3 的中性区间保持一致

NEWS_CAPABILITY = "event_extraction"
MARKET_CAPABILITY = "market_state"
QUANT_CAPABILITY = "metric_aggregation"
PREDICTION_CAPABILITY = "direction_accuracy"

#: 能力 → 正确性层（用户提出的五层归因）
CAPABILITY_LAYER = {
    NEWS_CAPABILITY: "input_accuracy",          # 引文是否真的来自原文
    MARKET_CAPABILITY: "processing_accuracy",   # 计算是否正确
    QUANT_CAPABILITY: "processing_accuracy",
    PREDICTION_CAPABILITY: "prediction_performance",
}

#: 当前阶段（系统能力建设期）：L1/L2 是硬门槛，L3 只记录不卡关
GATE_CAPABILITIES = frozenset({NEWS_CAPABILITY, MARKET_CAPABILITY, QUANT_CAPABILITY})

MARKET_AS_OF = {
    "dev": ["2025-03-31T15:00:00+08:00", "2025-05-30T15:00:00+08:00"],
    "holdout": ["2025-09-30T15:00:00+08:00"],
}


def _split_of(day: str) -> str | None:
    """按发布时间切分；落在 purge 区返回 None（两侧都不用）。"""
    boundary = date.fromisoformat(SPLIT_BOUNDARY)
    moment = date.fromisoformat(day)
    if abs((moment - boundary).days) <= PURGE_DAYS:
        return None
    return "dev" if moment < boundary else "holdout"


def _case(
    *,
    suite_id: str,
    level: int,
    capability: str,
    agent_name: str | None,
    as_of: str,
    instrument_id: str | None,
    split: str,
    category: str,
    is_counterexample: bool,
    setup: dict[str, Any],
    expected: dict[str, Any],
    notes: str | None = None,
) -> dict[str, Any]:
    return {
        "case_id": f"c-{uuid.uuid4().hex[:12]}",
        "suite_id": suite_id,
        "level": level,
        "capability": capability,
        "agent_name": agent_name,
        "as_of": as_of,
        "instrument_id": instrument_id,
        "split": split,
        "category": category,
        "is_counterexample": 1 if is_counterexample else 0,
        "setup_json": json.dumps(setup, ensure_ascii=False),
        "expected_json": json.dumps(expected, ensure_ascii=False),
        "notes": notes,
        "correctness_layer": CAPABILITY_LAYER.get(capability),
        "is_gate": 1 if capability in GATE_CAPABILITIES else 0,
        "created_at": iso_ts(now()),
    }


def build_suite(conn: Any, *, limit_per_split: int = 15) -> dict[str, Any]:
    suite_id = f"eval-{SUITE_VERSION}-{uuid.uuid4().hex[:6]}"
    spec = {
        "version": SUITE_VERSION,
        "split_boundary": SPLIT_BOUNDARY,
        "purge_days": PURGE_DAYS,
        "neutral_band": NEUTRAL_BAND,
        "levels": {
            "L1": "单 Agent 专业能力（领域内可靠性与可复核性）",
            "L2": "协作能力：V1 未实现，明确记录为缺口",
            "L3": "预测能力：本版只做方向命中，概率校准待 H3-003",
        },
        "capabilities": {
            NEWS_CAPABILITY: "证据可定位、事件类型合法、不确定性非空",
            MARKET_CAPABILITY: "指数标的正确、指标量级合理、概率必须标未校准",
            QUANT_CAPABILITY: "指标与数据库重算一致",
            PREDICTION_CAPABILITY: "方向命中（按中性区间判定对错）",
        },
        "phase": "capability_building",
        "gates": {
            "L1_input_and_processing": "hard gate",
            "L2_collaboration": "hard gate（尚未实现）",
            "L3_prediction": "记录，不作通过条件",
        },
        "correctness_layers": [
            "input_accuracy", "processing_accuracy", "collaboration",
            "reasoning_quality", "prediction_performance",
        ],
        "notes": [
            "指标分开报，不合成总分",
            "反例必须保留在评估集中，不得剔除",
            "holdout 不得用于调参",
        ],
    }
    conn.execute(
        "INSERT INTO eval_suite (suite_id, version, description, spec_json, created_at) "
        "VALUES (?,?,?,?,?)",
        (
            suite_id, SUITE_VERSION,
            "统一评估集 V1：L1 专业能力 + L3 方向命中",
            json.dumps(spec, ensure_ascii=False), iso_ts(now()),
        ),
    )

    cases: list[dict[str, Any]] = []

    # ---- L1: News 事件抽取 ------------------------------------------------
    rows = conn.execute(
        """
        SELECT p.prediction_id, p.event_id, p.market_direction, p.direction,
               e.publish_date, e.stock_code, e.sample_tag
        FROM prediction p JOIN event e ON e.event_id = p.event_id
        ORDER BY e.publish_date
        """
    ).fetchall()
    dev_n = hold_n = 0
    for row in rows:
        split = _split_of(row["publish_date"])
        if split is None:
            continue
        if split == "dev" and dev_n >= limit_per_split:
            continue
        if split == "holdout" and hold_n >= limit_per_split:
            continue
        direction = row["market_direction"] or row["direction"]
        # 反例：模型弃权（flat）的事件必须留在集内，否则只会看到「有观点」的样本
        counter = direction in (None, "flat", "unknown")
        cases.append(_case(
            suite_id=suite_id, level=1, capability=NEWS_CAPABILITY,
            agent_name="news", as_of=f"{row['publish_date']}T23:59:59+08:00",
            instrument_id=None, split=split,
            category="abstained" if counter else "directional",
            is_counterexample=counter,
            setup={"event_id": row["event_id"], "prediction_id": row["prediction_id"]},
            expected={
                "min_evidence": 2,
                "require_all_quotes_locatable": True,
                "require_event_type_in_taxonomy": True,
                "allowed_event_types": sorted(ALLOWED_EVENT_TYPES),
                "require_nonempty_uncertainty": True,
            },
            notes=f"sample_tag={row['sample_tag']}",
        ))
        if split == "dev":
            dev_n += 1
        else:
            hold_n += 1

    # ---- L1: Market 市场状态 ----------------------------------------------
    for split, moments in MARKET_AS_OF.items():
        for moment in moments:
            cases.append(_case(
                suite_id=suite_id, level=1, capability=MARKET_CAPABILITY,
                agent_name="market", as_of=moment,
                instrument_id="CN_INDEX_SSE_000001", split=split,
                category="normal", is_counterexample=False,
                setup={"instrument_id": "CN_INDEX_SSE_000001"},
                expected={
                    # 指数量级检查：若又取成个股（约 12 元）立刻失败
                    "close_min": 1000.0,
                    "close_max": 20000.0,
                    "min_base_rate_samples": 200,
                    "require_regime_in": ["risk_on", "neutral", "risk_off"],
                    "require_uncalibrated": True,
                },
                notes="指数身份与量级双检",
            ))

    # ---- L1: Quant 指标聚合 -----------------------------------------------
    exps = conn.execute(
        "SELECT experiment_id FROM experiment ORDER BY created_at DESC LIMIT 3"
    ).fetchall()
    for exp in exps:
        cases.append(_case(
            suite_id=suite_id, level=1, capability=QUANT_CAPABILITY,
            agent_name="quant", as_of=now().isoformat(timespec="seconds"),
            instrument_id=None, split="dev", category="normal", is_counterexample=False,
            setup={"experiment_id": exp["experiment_id"]},
            expected={"recompute_from_db": True, "tolerance": 1e-9},
            notes="指标必须与数据库独立重算一致",
        ))

    # ---- L3: 方向命中 -----------------------------------------------------
    jrows = conn.execute(
        """
        SELECT j.prediction_id, j.experiment_id, j.excess_return, j.action,
               p.market_direction, p.direction, e.publish_date, p.window_status
        FROM judgment j
        JOIN prediction p ON p.prediction_id = j.prediction_id
        JOIN event e ON e.event_id = j.event_id
        WHERE j.holding_days = 5 AND j.excess_return IS NOT NULL
          -- 方向命中依赖预测窗口：窗口状态非 valid 的样本不得进入正式评估
          AND p.window_status = 'valid'
        ORDER BY e.publish_date
        """
    ).fetchall()
    excluded_l3 = conn.execute(
        """
        SELECT p.window_status AS st, COUNT(*) AS n
        FROM judgment j JOIN prediction p ON p.prediction_id = j.prediction_id
        WHERE j.holding_days = 5 AND j.excess_return IS NOT NULL
          AND p.window_status <> 'valid'
        GROUP BY p.window_status
        """
    ).fetchall()
    if excluded_l3:
        detail = {r["st"]: r["n"] for r in excluded_l3}
        print(f"    L3 排除窗口状态非 valid 的样本：{detail}")

    l3_dev = l3_hold = 0
    for row in jrows:
        split = _split_of(row["publish_date"])
        if split is None:
            continue
        if split == "dev" and l3_dev >= limit_per_split:
            continue
        if split == "holdout" and l3_hold >= limit_per_split:
            continue
        direction = row["market_direction"] or row["direction"]
        excess = float(row["excess_return"])
        if direction == "up":
            correct = excess > NEUTRAL_BAND
        elif direction == "down":
            correct = excess < -NEUTRAL_BAND
        else:
            correct = abs(excess) <= NEUTRAL_BAND
        cases.append(_case(
            suite_id=suite_id, level=3, capability=PREDICTION_CAPABILITY,
            agent_name="news", as_of=f"{row['publish_date']}T23:59:59+08:00",
            instrument_id=None, split=split,
            category="hit" if correct else "miss",
            is_counterexample=not correct,   # 判断错误的案例必须留在集内
            setup={"prediction_id": row["prediction_id"], "experiment_id": row["experiment_id"]},
            expected={
                "direction": direction,
                "neutral_band": NEUTRAL_BAND,
                "realized_excess": excess,
                "action": row["action"],
            },
            notes="方向命中判定，非收益判定",
        ))
        if split == "dev":
            l3_dev += 1
        else:
            l3_hold += 1

    for case in cases:
        conn.execute(
            """
            INSERT INTO eval_case (case_id, suite_id, level, capability, agent_name, as_of,
                                   instrument_id, split, category, is_counterexample,
                                   setup_json, expected_json, notes, created_at,
                                   correctness_layer, is_gate)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                case["case_id"], case["suite_id"], case["level"], case["capability"],
                case["agent_name"], case["as_of"], case["instrument_id"], case["split"],
                case["category"], case["is_counterexample"], case["setup_json"],
                case["expected_json"], case["notes"], case["created_at"],
                case["correctness_layer"], case["is_gate"],
            ),
        )
    conn.commit()

    return {
        "suite_id": suite_id,
        "n_cases": len(cases),
        "by_capability": _count(cases, "capability"),
        "by_split": _count(cases, "split"),
        "by_level": _count(cases, "level"),
        "n_counterexamples": sum(c["is_counterexample"] for c in cases),
    }


def _count(cases: list[dict[str, Any]], key: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for case in cases:
        out[str(case[key])] = out.get(str(case[key]), 0) + 1
    return out
