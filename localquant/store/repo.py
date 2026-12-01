"""数据库读写辅助。所有写入都遵守只追加与版本绑定的约束。"""

from __future__ import annotations

import hashlib
import json
import uuid
from pathlib import Path
from typing import Any

from store.timeutil import iso_ts, now

SNAPSHOT_PATH = (
    Path(__file__).resolve().parent.parent / "data" / "snapshots" / "probe-001" / "sample.json"
)


def get_event(conn: Any, event_id: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM event WHERE event_id = ?", (event_id,)).fetchone()
    return dict(row) if row else None


def list_events(conn: Any, *, limit: int = 20) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM event ORDER BY publish_date, stock_code LIMIT ?", (limit,)
    ).fetchall()
    return [dict(r) for r in rows]


def snapshot_version(path: Path = SNAPSHOT_PATH) -> str:
    """数据版本：由样本清单的 LF 归一化内容哈希派生，与探针报告一致。"""
    if not path.exists():
        return "no-snapshot"
    data = path.read_bytes().replace(b"\r\n", b"\n")
    return f"probe-001:{hashlib.sha256(data).hexdigest()[:12]}"


def latest_prediction_run(conn: Any, event_id: str, as_of: str) -> str | None:
    """Select a prediction whose inputs and recorded output both predate the task cutoff."""
    row = conn.execute(
        """
        SELECT run_id FROM prediction
        WHERE event_id=? AND julianday(COALESCE(information_cutoff_at, as_of)) <= julianday(?)
          AND julianday(created_at) <= julianday(?)
        ORDER BY created_at DESC, prediction_id DESC LIMIT 1
        """, (event_id, as_of, as_of),
    ).fetchone()
    return row["run_id"] if row else None


def insert_run(
    conn: Any,
    *,
    agent: str,
    model: str,
    model_version: str | None,
    prompt_id: str,
    prompt_hash: str,
    data_version: str,
    as_of: str,
    input_ref: str,
    params: dict[str, Any],
    tokens_in: int | None,
    tokens_out: int | None,
    cost_usd: float | None,
    cache_hit: bool,
    latency_ms: int,
    status: str,
    error_message: str | None = None,
    started_at: str | None = None,
    raw_output_path: str | None = None,
) -> str:
    run_id = f"run-{uuid.uuid4().hex[:16]}"
    started = started_at or iso_ts(now())
    conn.execute(
        """
        INSERT INTO run (
            run_id, agent, model, model_version, prompt_id, prompt_hash, data_version,
            as_of, input_ref, params_json, raw_output_path, tokens_in, tokens_out,
            cost_usd, cache_hit, latency_ms, status, error_message, started_at, finished_at
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            run_id, agent, model, model_version, prompt_id, prompt_hash, data_version,
            as_of, input_ref, json.dumps(params, ensure_ascii=False), raw_output_path,
            tokens_in, tokens_out, cost_usd, 1 if cache_hit else 0, latency_ms,
            status, error_message, started, iso_ts(now()),
        ),
    )
    return run_id


def insert_prediction(
    conn: Any,
    *,
    run_id: str,
    event_id: str,
    as_of: str,
    direction: str,
    horizon_days: int,
    p_up: float,
    confidence: float,
    evidence: list[dict[str, Any]],
    uncertainty: list[str],
    data_version: str,
    counter_evidence: list[dict[str, Any]] | None = None,
    market_direction: str | None = None,
    trading_action: str | None = None,
    analysis_version: str = "v1",
    # --- 预测窗口（迁移 017）：原始声明，不由 Claim 反推 ---
    window_type: str | None = None,
    window_start: str | None = None,
    window_end: str | None = None,
    window_unit: str | None = None,
    window_length: int | None = None,
    calendar_version: str | None = None,
    information_cutoff_at: str | None = None,
    window_status: str = "unknown",
) -> str:
    """写入预测。

    `direction` 是 v1 的遗留字段，v2 起以 `market_direction` 为准。
    v2 的 `unknown` 在 `direction` 中投影为 'flat'（CHECK 只允许 up/down/flat），
    因此**任何 v2 统计都必须读 market_direction，不得读 direction**。
    """
    prediction_id = f"pred-{uuid.uuid4().hex[:16]}"
    conn.execute(
        """
        INSERT INTO prediction (
            prediction_id, run_id, event_id, hypothesis_id, as_of, direction,
            horizon_days, p_up, confidence, evidence_json, counter_evidence_json,
            uncertainty_json, data_version, created_at,
            market_direction, trading_action, analysis_version,
            window_type, window_start, window_end, window_unit,
            window_length, calendar_version, information_cutoff_at, window_status
        ) VALUES (?,?,?,NULL,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            prediction_id, run_id, event_id, as_of, direction,
            horizon_days, p_up, confidence,
            json.dumps(evidence, ensure_ascii=False),
            json.dumps(counter_evidence, ensure_ascii=False) if counter_evidence else None,
            json.dumps(uncertainty, ensure_ascii=False),
            data_version, iso_ts(now()),
            market_direction, trading_action, analysis_version,
            window_type, window_start, window_end, window_unit,
            window_length, calendar_version, information_cutoff_at, window_status,
        ),
    )
    return prediction_id
