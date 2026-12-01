"""Prepare the SSE 2025 pilot cohort and reproducible announcement-only inputs."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from datetime import date
from pathlib import Path

from pdfminer.pdfexceptions import PDFException

from agents.news_agent import information_cutoff
from data_layer.pdf_text import extract
from quant.calendar_source import load_calendar_source
from quant.windows import forward_window
from store.timeutil import iso_ts, parse_ts
from web.server import ANNOUNCEMENT_DIR, DEFAULT_DB, ROOT, connect

START = "2025-01-01"
SPLIT = "2025-07-01"
END = "2025-12-31"
HORIZON = 5
PURGE_DAYS = 5
DEVELOPMENT_CUTOFF_POLICY = "minute_or_shanghai_day_end"


def cutoff_for_event(event: dict) -> str | None:
    day = event["publish_date"]
    if event["publish_time_precision"] == "day":
        return information_cutoff(publish_date=day, publish_time=None)
    if event["publish_time_precision"] == "minute" and event["publish_time"]:
        try:
            moment = parse_ts(event["publish_time"])
        except ValueError:
            return None
        if moment.date() == date.fromisoformat(day):
            return iso_ts(moment)
    return None


def sample_split(day: str, outcome_end: str, calendar: list[str]) -> str:
    before = [session for session in calendar if session < SPLIT][-PURGE_DAYS:]
    after = [session for session in calendar if session >= SPLIT][:PURGE_DAYS]
    if len(before) != PURGE_DAYS or len(after) != PURGE_DAYS:
        raise ValueError("日历无法覆盖切分边界两侧的隔离期")
    if before[0] <= day <= after[-1] or (day < SPLIT <= outcome_end):
        return "quarantine"
    return "development" if day < SPLIT else "holdout"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _announcement_path(raw_path: str) -> Path:
    path = (ROOT / raw_path).resolve()
    if not path.is_relative_to(ANNOUNCEMENT_DIR.resolve()) or path.suffix.lower() != ".pdf":
        raise ValueError("公告不在登记的 PDF 归档目录")
    return path


def load_announcement_input(sample: dict) -> str:
    """Return only verified announcement text for a prepared model input."""
    path = _announcement_path(sample["raw_path"])
    expected = sample["pdf_sha256"]
    if _sha(path.read_bytes()) != expected:
        raise ValueError("公告 PDF 与样本清单指纹不符")
    text = extract(path).text
    if _sha(path.read_bytes()) != expected or _sha(text.encode("utf-8")) != sample["text_sha256"]:
        raise ValueError("公告文本与样本清单指纹不符")
    return text


def prepare_samples(conn, source) -> dict:
    if not source.verified or not source.calendar or not source.coverage:
        raise RuntimeError("上交所交易日历未通过核验")
    days = source.calendar.dates
    events = conn.execute("""
        SELECT e.event_id, e.stock_code, e.publish_date, e.publish_time, e.publish_time_precision,
               e.raw_path, e.source_url
        FROM event e
        WHERE substr(e.stock_code, 1, 2) IN ('60','68')
          AND e.publish_date BETWEEN ? AND ?
          AND EXISTS (SELECT 1 FROM prediction p WHERE p.event_id=e.event_id)
        ORDER BY e.publish_date, e.event_id
    """, (START, END))
    inputs, excluded = [], []
    for row in events:
        event = dict(row)
        day = event["publish_date"]
        cutoff = cutoff_for_event(event)
        window = forward_window(
            event_date=day, horizon=HORIZON, calendar=days,
            calendar_version=source.version, coverage=source.coverage,
        )
        exit_day = source.calendar.shift(window.start, HORIZON) if window.start else None
        sample = {**event, "information_cutoff_at": cutoff, "window_start": window.start,
                  "window_end": window.end, "evaluation_exit": exit_day,
                  "calendar_version": window.calendar_version}
        if cutoff is None:
            excluded.append({**sample, "reason": "publication_time_unverified"})
            continue
        if window.status != "valid" or not exit_day or not source.coverage.verified_version(
            day, exit_day, source.version,
        ):
            excluded.append({**sample, "reason": "calendar_window_unverified"})
            continue
        selection = sample_split(day, exit_day, days)
        if selection == "quarantine":
            excluded.append({**sample, "reason": "split_quarantine"})
            continue
        try:
            path = _announcement_path(event["raw_path"] or "")
            fingerprint = _sha(path.read_bytes())
            extracted = extract(path)
            if fingerprint != _sha(path.read_bytes()) or not extracted.text.strip():
                raise ValueError("公告已变更或没有可提取的正文")
        except (OSError, ValueError, PDFException) as exc:
            excluded.append({**sample, "reason": "announcement_unusable", "detail": str(exc)})
            continue
        inputs.append({
            **sample, "split": selection, "pdf_sha256": fingerprint,
            "text_sha256": _sha(extracted.text.encode("utf-8")),
            "pages_used": extracted.pages_used, "pages_total": extracted.pages_total,
            "text_truncated": extracted.truncated,
        })
    return {
        "schema_version": 1, "market": "SSE", "range": [START, END],
        "cutoff_policy": DEVELOPMENT_CUTOFF_POLICY,
        "holdout_starts": SPLIT, "purge_trading_days_each_side": PURGE_DAYS,
        "horizon_trading_days": HORIZON, "calendar_snapshot": source.version,
        "counts": dict(Counter([sample["split"] for sample in inputs] +
                               [sample["reason"] for sample in excluded])),
        "model_inputs": inputs, "excluded": excluded,
    }


if __name__ == "__main__":
    with connect(DEFAULT_DB) as conn:
        print(json.dumps(prepare_samples(conn, load_calendar_source("SSE")), ensure_ascii=False, indent=2))
