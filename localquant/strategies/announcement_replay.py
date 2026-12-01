"""Build a separately labelled, auditable historical announcement input set."""

from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

from agents.news_replay import reconstruct
from models.deepseek import ModelCallError
from store.db import connect
from store.timeutil import cutoff_on, parse_ts
from strategies.weekly_research import (
    FIRST_SIGNAL_LOOKBACK_DAYS, REBALANCE_CUTOFF, REPLAY_PUBLICATION_POLICY, ReplayData, Signal, weekly_windows,
)

LATENCY_MINUTES = 30
HORIZON_SESSIONS = 5
MAX_MODEL_CALLS = 30


def _market_context(data: ReplayData, code: str, publish_day: str) -> dict:
    days = [day for day in data.days if day < publish_day][-6:]
    result = {"last_session": days[-1] if days else None}
    for label, bars in (("stock", data.stocks[code]), ("index", data.index)):
        result[f"{label}_return_5d"] = (
            bars[days[-1]].close / bars[days[0]].close - 1
            if len(days) == 6 and all(day in bars for day in days) else None
        )
    return result


def with_announcement_replay(path: Path, data: ReplayData, coverage: dict, *, start: str,
                             end: str, adapter, extra_events=(), prepare_original=None) -> tuple[ReplayData, dict]:
    codes = sorted(data.stocks)
    marks = ",".join("?" for _ in codes)
    with closing(connect(path, readonly=True)) as db:
        rows = [dict(row) for row in db.execute(f"""
            SELECT event_id, stock_code, publish_date, publish_time, publish_time_precision, ingest_time,
                   timestamp_confidence, source, source_url, raw_path, raw_sha256, revision_no
            FROM event WHERE stock_code IN ({marks}) AND publish_date BETWEEN ? AND ?
            ORDER BY publish_date, publish_time, event_id
        """, (*codes, data.days[0], end))]
    decisions = []
    previous = None
    for decision, execution in weekly_windows(data.days, start).items():
        cutoff = cutoff_on(data.days[decision], REBALANCE_CUTOFF)
        decisions.append((previous or cutoff - timedelta(days=FIRST_SIGNAL_LOOKBACK_DAYS),
                          cutoff, data.days[execution]))
        previous = cutoff
    excluded, audit, signals = [], [], []
    attempts = 0
    rows.extend(extra_events)
    rows.sort(key=lambda row: (row["publish_date"], row["publish_time"] or "", "pdf_url" in row, row["event_id"]))
    seen = set()
    for event in rows:
        event_id = event["event_id"]
        code = event["stock_code"]
        exclude = {"event_id": event_id, "stock_code": code, "publish_date": event["publish_date"],
                   "precision": event["publish_time_precision"], "source_url": event["source_url"]}
        if "title" in event:
            exclude["title"] = event["title"]
        if event["publish_time_precision"] != "minute" or not event["publish_time"]:
            excluded.append({**exclude, "reason": "missing_minute_timestamp"})
            continue
        if event["revision_no"] != 0:
            excluded.append({**exclude, "reason": "revised_document"})
            continue
        external = "pdf_url" in event
        if not external and (not event["raw_path"] or not event["raw_sha256"]):
            excluded.append({**exclude, "reason": "unverified_document"})
            continue
        publish = parse_ts(event["publish_time"])
        available = publish + timedelta(minutes=LATENCY_MINUTES)
        window = [day for day in data.days if day > event["publish_date"]][:HORIZON_SESSIONS]
        if len(window) != HORIZON_SESSIONS or not any(
            prior < available <= cutoff and window[0] <= fill <= window[-1]
            for prior, cutoff, fill in decisions
        ):
            excluded.append({**exclude, "reason": "outside_weekly_execution_window"})
            continue
        if attempts >= MAX_MODEL_CALLS:
            excluded.append({**exclude, "reason": "model_call_limit"})
            continue
        attempts += 1
        try:
            kwargs = {}
            if external:
                event, archive = prepare_original(event)
                kwargs["archive"] = archive
                exclude.update(pdf_sha256=event["raw_sha256"], source_url=event["source_url"])
            fingerprint = (code, event["publish_date"], event["raw_sha256"])
            if fingerprint in seen:
                excluded.append({**exclude, "reason": "duplicate_document"})
                continue
            record = reconstruct(adapter, event, available, window, _market_context(data, code, event["publish_date"]),
                                 **kwargs)
            seen.add(fingerprint)
        except (ModelCallError, OSError, RuntimeError, ValueError) as error:
            excluded.append({**exclude, "reason": "model_unavailable" if isinstance(error, ModelCallError)
                             else "document_or_evidence_invalid", "error_type": type(error).__name__})
            continue
        signal_id = f"replay:{event_id}"
        score = {"up": 1.0, "flat": 0.0, "down": -1.0}[record["direction"]]
        signals.append(Signal(signal_id, code, available, score, event["source_url"],
                              valid_from=window[0], valid_through=window[-1]))
        audit.append({**record, "signal_id": signal_id, "score": score, "original_ingest_at": event["ingest_time"]})
    return replace(data, announcements=signals), {
        **coverage, "announcement_mode": "historically_reconstructed",
        "announcements": {
            "cutoff_policy": REPLAY_PUBLICATION_POLICY,
            "source_events": len(rows), "eligible_signals": len(signals),
            "simulated_latency_minutes": LATENCY_MINUTES, "forecast_horizon_sessions": HORIZON_SESSIONS,
            "model_attempts": attempts, "audit": audit, "excluded": excluded,
        },
    }
