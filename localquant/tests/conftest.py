"""测试公共夹具：一个已应用迁移的临时数据库。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from store.db import apply_migrations, connect


@pytest.fixture()
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "research.db"


@pytest.fixture()
def conn(db_path: Path) -> sqlite3.Connection:
    connection = connect(db_path)
    apply_migrations(connection)
    yield connection
    connection.close()


def make_event(**overrides: object) -> dict[str, object]:
    """一条合法 event 记录。测试用不同 overrides 制造非法组合。"""
    row: dict[str, object] = {
        "event_id": "E0001",
        "stock_code": "600000",
        "event_type": "earnings_forecast",
        "event_time": "2024-04-28T18:00:00+08:00",
        "publish_date": "2024-04-28",
        "publish_time": "2024-04-28T18:05:00+08:00",
        "publish_time_precision": "minute",
        "timestamp_confidence": 0.9,
        "ingest_time": "2024-04-28T18:07:30+08:00",
        "source": "test",
        "source_url": "https://example.com/a.pdf",
        "raw_path": "data/raw/announcements/a.pdf",
        "raw_sha256": "0" * 64,
        "content_hash": "0" * 64,
        "revision_no": 0,
        "supersedes_event_id": None,
        "created_at": "2024-04-28T18:07:30+08:00",
    }
    row.update(overrides)
    return row


def insert_event(conn: sqlite3.Connection, **overrides: object) -> None:
    row = make_event(**overrides)
    columns = ", ".join(row)
    placeholders = ", ".join("?" for _ in row)
    conn.execute(
        f"INSERT INTO event ({columns}) VALUES ({placeholders})",
        tuple(row.values()),
    )
    conn.commit()


def make_run(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "run_id": "R0001",
        "agent": "news_agent",
        "model": "test-model",
        "model_version": "0.0.1",
        "prompt_id": "news.classify",
        "prompt_hash": "a" * 64,
        "data_version": "dv-2024-04-28",
        "as_of": "2024-04-28T19:00:00+08:00",
        "input_ref": "E0001",
        "params_json": "{}",
        "raw_output_path": None,
        "tokens_in": 100,
        "tokens_out": 50,
        "cost_usd": 0.001,
        "cache_hit": 0,
        "latency_ms": 1200,
        "status": "success",
        "error_message": None,
        "started_at": "2024-04-28T18:58:00+08:00",
        "finished_at": "2024-04-28T18:58:01+08:00",
    }
    row.update(overrides)
    return row


def insert_run(conn: sqlite3.Connection, **overrides: object) -> None:
    row = make_run(**overrides)
    columns = ", ".join(row)
    placeholders = ", ".join("?" for _ in row)
    conn.execute(f"INSERT INTO run ({columns}) VALUES ({placeholders})", tuple(row.values()))
    conn.commit()


def make_hypothesis(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "hypothesis_id": "H-2026-001",
        "statement": "业绩预告公告后 1-5 日存在与预期差同向的漂移",
        "event_type": "earnings_forecast",
        "universe": "沪深主板，剔除 ST 与上市不足 60 日标的",
        "horizon_days": 5,
        "observable": "CAR_5",
        "falsification_condition": "block bootstrap 95% CI 包含 0",
        "sample_start": "2018-01-01",
        "sample_end": "2024-12-31",
        "cost_assumptions_json": '{"commission": 0.00025, "stamp_duty": 0.0005}',
        "preregistered_at": "2026-11-17T17:00:00+08:00",
        "status": "registered",
        "revision_of": None,
        "closed_at": None,
    }
    row.update(overrides)
    return row


def insert_hypothesis(conn: sqlite3.Connection, **overrides: object) -> None:
    row = make_hypothesis(**overrides)
    columns = ", ".join(row)
    placeholders = ", ".join("?" for _ in row)
    conn.execute(
        f"INSERT INTO hypothesis ({columns}) VALUES ({placeholders})", tuple(row.values())
    )
    conn.commit()
