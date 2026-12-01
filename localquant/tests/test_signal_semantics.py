"""v2 信号语义测试：方向与动作必须分开，且不得互相矛盾。

这些规则看起来琐碎，但它们决定了后面所有统计的分母：
一旦允许「方向 down + 动作 buy」，收益归因就再也解释不清了。
"""

from __future__ import annotations

import sqlite3

import pytest
from pydantic import ValidationError

from agents.schemas import EventAnalysisDraftV2

from conftest import insert_event, insert_run

BASE = {
    "event_type": "earnings_forecast",
    "market_direction": "up",
    "trading_action": "buy",
    "action_reason": "业绩预告增长区间明确高于预期",
    "horizon_days": 5,
    "p_up": 0.7,
    "confidence": 0.6,
    "magnitude": "medium",
    "evidence": [{"claim": "增长", "quote": "比上年同期增长：20%-40%", "locator": "表格第 1 行"}],
    "uncertainty": ["缺少市场一致预期"],
    "info_sufficiency": "sufficient",
    "needs_more_info": [],
}


def test_valid_buy_passes() -> None:
    draft = EventAnalysisDraftV2.model_validate(BASE)
    assert draft.trading_action == "buy"


def test_buy_requires_up() -> None:
    with pytest.raises(ValidationError, match="buy 只能对应"):
        EventAnalysisDraftV2.model_validate({**BASE, "market_direction": "flat"})


def test_down_maps_to_avoid_not_short() -> None:
    """down 是方向判断，不是做空；可执行动作是 avoid。"""
    draft = EventAnalysisDraftV2.model_validate({
        **BASE,
        "market_direction": "down",
        "trading_action": "avoid",
        "p_up": 0.2,
        "action_reason": "预计负向反应，回避",
    })
    assert draft.trading_action == "avoid"


def test_abstain_requires_insufficient_info() -> None:
    with pytest.raises(ValidationError, match="abstain"):
        EventAnalysisDraftV2.model_validate({
            **BASE,
            "market_direction": "unknown",
            "trading_action": "abstain",
            "info_sufficiency": "sufficient",
            "needs_more_info": [],
        })


def test_abstain_with_insufficient_info_passes() -> None:
    draft = EventAnalysisDraftV2.model_validate({
        **BASE,
        "market_direction": "unknown",
        "trading_action": "abstain",
        "info_sufficiency": "insufficient",
        "needs_more_info": ["公告未披露具体金额"],
    })
    assert draft.trading_action == "abstain"


def test_flat_cannot_masquerade_as_confident_half() -> None:
    """flat 是「没有方向性判断」，不许配上高置信度的 0.5 假装是中性概率。"""
    with pytest.raises(ValidationError, match="flat"):
        EventAnalysisDraftV2.model_validate({
            **BASE,
            "market_direction": "flat",
            "trading_action": "watch",
            "p_up": 0.5,
            "confidence": 0.8,
        })


def test_flat_with_low_confidence_passes() -> None:
    draft = EventAnalysisDraftV2.model_validate({
        **BASE,
        "market_direction": "flat",
        "trading_action": "watch",
        "p_up": 0.5,
        "confidence": 0.3,
    })
    assert draft.market_direction == "flat"


# ---------------------------------------------------------------------------
# 数据库层同样要拦住矛盾组合
# ---------------------------------------------------------------------------


def _insert_prediction(conn: sqlite3.Connection, **overrides) -> None:
    row = {
        "prediction_id": "P0001",
        "run_id": "R0001",
        "event_id": "E0001",
        "as_of": "2024-04-28T19:00:00+08:00",
        "direction": "up",
        "horizon_days": 5,
        "p_up": 0.6,
        "confidence": 0.5,
        "evidence_json": "[]",
        "uncertainty_json": "[]",
        "data_version": "dv-2024-04-28",
        "created_at": "2024-04-28T19:00:00+08:00",
        "market_direction": "up",
        "trading_action": "buy",
        "analysis_version": "v2",
    }
    row.update(overrides)
    columns = ", ".join(row)
    placeholders = ", ".join("?" for _ in row)
    conn.execute(f"INSERT INTO prediction ({columns}) VALUES ({placeholders})", tuple(row.values()))
    conn.commit()


def test_db_rejects_buy_without_up(conn: sqlite3.Connection) -> None:
    insert_event(conn)
    insert_run(conn)
    with pytest.raises(sqlite3.IntegrityError, match="buy"):
        _insert_prediction(conn, market_direction="flat", trading_action="buy")


def test_db_rejects_unknown_enum_values(conn: sqlite3.Connection) -> None:
    insert_event(conn)
    insert_run(conn)
    with pytest.raises(sqlite3.IntegrityError, match="market_direction"):
        _insert_prediction(conn, market_direction="sideways", trading_action="watch")


def test_db_accepts_valid_v2_row(conn: sqlite3.Connection) -> None:
    insert_event(conn)
    insert_run(conn)
    _insert_prediction(conn, market_direction="down", trading_action="avoid", direction="down")
    row = conn.execute(
        "SELECT market_direction, trading_action, analysis_version FROM prediction"
    ).fetchone()
    assert row["market_direction"] == "down"
    assert row["trading_action"] == "avoid"
    assert row["analysis_version"] == "v2"


def test_v1_rows_default_to_v1_version(conn: sqlite3.Connection) -> None:
    """遗留行必须被明确标记为 v1，否则新旧版本会被混在一起统计。"""
    insert_event(conn)
    insert_run(conn)
    _insert_prediction(
        conn, market_direction=None, trading_action=None, analysis_version="v1"
    )
    row = conn.execute("SELECT analysis_version FROM prediction").fetchone()
    assert row["analysis_version"] == "v1"
