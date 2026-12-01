"""标的身份与评估集的约束测试。"""

from __future__ import annotations

import sqlite3
from datetime import date, timedelta

import pytest

from evaluation.builder import PURGE_DAYS, SPLIT_BOUNDARY, _split_of
from quant import securities
from quant.securities import AmbiguousInstrument, Security, make_instrument_id


# ---------------------------------------------------------------------------
# 标的身份（ADR-007 的架构后果）
# ---------------------------------------------------------------------------


def test_index_and_stock_share_ticker_but_not_identity() -> None:
    index_id = make_instrument_id("index", "SSE", "000001")
    stock_id = make_instrument_id("stock", "SZSE", "000001")
    assert index_id == "CN_INDEX_SSE_000001"
    assert stock_id == "CN_STOCK_SZSE_000001"
    assert index_id != stock_id


def test_bare_ticker_is_rejected_by_id_lookup(conn: sqlite3.Connection) -> None:
    """裸代码不能作为身份：000001 既是上证指数也是平安银行。"""
    with pytest.raises(AmbiguousInstrument, match="instrument_type"):
        securities.by_ticker(conn, "000001")


def test_index_security_has_index_symbol(conn: sqlite3.Connection) -> None:
    # 迁移 008 已种子化上证指数，这里直接验证身份与供应商符号
    security = securities.load(conn, securities.INDEX_INSTRUMENT_ID)
    assert security.symbol("eastmoney") == "1.000001"
    assert security.instrument_type == "index"
    assert security.exchange == "SSE"


def test_unknown_provider_symbol_raises() -> None:
    security = Security("CN_STOCK_SZSE_000001", "stock", "SZSE", "000001", "平安银行",
                        {"eastmoney": "0.000001"})
    with pytest.raises(KeyError, match="sina"):
        security.symbol("sina")


# ---------------------------------------------------------------------------
# 切分与 purge
# ---------------------------------------------------------------------------


def test_split_uses_time_not_randomness() -> None:
    assert _split_of("2024-07-01") == "dev"
    assert _split_of("2025-06-01") == "dev"
    assert _split_of("2025-08-01") == "holdout"
    assert _split_of("2025-12-01") == "holdout"


def test_purge_window_around_boundary_is_excluded() -> None:
    """边界附近的事件两侧都不用——否则评估窗口会跨进留出集。"""
    boundary = date.fromisoformat(SPLIT_BOUNDARY)
    for offset in (-PURGE_DAYS, 0, PURGE_DAYS):
        day = (boundary + timedelta(days=offset)).isoformat()
        assert _split_of(day) is None, f"{day} 应落在 purge 区"


# ---------------------------------------------------------------------------
# 评估结果只追加
# ---------------------------------------------------------------------------


def _has_trigger(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='trigger' AND name=?", (name,)
    ).fetchone()
    return bool(row[0])


def test_eval_result_is_append_only(conn: sqlite3.Connection) -> None:
    assert _has_trigger(conn, "trg_eval_result_no_update")
    assert _has_trigger(conn, "trg_eval_result_no_delete")
    assert _has_trigger(conn, "trg_eval_case_no_delete")


def test_counterexample_requires_explicit_category(conn: sqlite3.Connection) -> None:
    """反例必须带分类，否则「反例覆盖」只是口头承诺。"""
    conn.execute(
        "INSERT INTO eval_suite (suite_id, version, description, spec_json, created_at) "
        "VALUES ('s1','v1','d','{}','2024-01-01T00:00:00+08:00')"
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            """
            INSERT INTO eval_case (case_id, suite_id, level, capability, agent_name, as_of,
                                   instrument_id, split, category, is_counterexample,
                                   setup_json, expected_json, created_at)
            VALUES ('c1','s1',1,'event_extraction','news','2024-01-01T00:00:00+08:00',
                    NULL,'dev','normal',1,'{}','{}','2024-01-01T00:00:00+08:00')
            """
        )
