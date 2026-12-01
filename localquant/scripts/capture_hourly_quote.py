"""Capture a delayed quote for research, with a persistent hourly request limit."""

import argparse
from contextlib import closing
from datetime import date, time, timedelta
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import re
import sqlite3

from data_layer.http import AccessBlocked, PoliteClient
from quant.calendar_source import SSE, load_calendar_source
from store.timeutil import TZ, iso_ts, now, parse_ts


URL = "https://api.ashareapi.com/v1/quote"
STORE = Path(__file__).resolve().parents[1] / "data/processed/quote_observations/hourly.db"
SYMBOL = re.compile(r"(?:sh(?:60|68)|sz(?:00|30))[0-9]{4}")


def market_window(timestamp):
    clock = timestamp.time()
    if not (time(9, 30) <= clock < time(11, 30) or time(13) <= clock < time(15)):
        return "outside_trading_hours"
    session = timestamp.date().isoformat()
    source = load_calendar_source(SSE)
    if (not source.verified or not source.coverage.verified_version(session, session, source.version)):
        return "calendar_unverified"
    return None if session in source.calendar.dates else "market_closed"


def _reserve(store, code, at):
    store.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(store)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS attempts (
            id INTEGER PRIMARY KEY, code TEXT NOT NULL, started_at TEXT NOT NULL,
            status TEXT NOT NULL, receipt TEXT
        )""")
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM attempts WHERE status = 'source_blocked' LIMIT 1").fetchone():
            return None, "source_suspended"
        previous = db.execute("SELECT started_at FROM attempts ORDER BY id DESC LIMIT 1").fetchone()
        if previous and at - parse_ts(previous[0]) < timedelta(hours=1):
            return None, "hourly_limit"
        cursor = db.execute("INSERT INTO attempts (code, started_at, status) VALUES (?, ?, 'started')",
                            (code, at.isoformat()))
        return cursor.lastrowid, None


def _store_result(store, attempt, receipt):
    with closing(sqlite3.connect(store)) as db, db:
        db.execute("UPDATE attempts SET status = ?, receipt = ? WHERE id = ?",
                   (receipt["status"], json.dumps(receipt, ensure_ascii=False, allow_nan=False), attempt))


def _quote(payload, session):
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        return {"status": "provider_no_data"}
    data = payload.get("data")
    if not isinstance(data, list) or not data or not isinstance(data[0], dict):
        return {"status": "provider_no_data"}
    latest = data[0]
    reported = latest.get("date")
    try:
        if date.fromisoformat(reported).isoformat() != reported:
            raise ValueError("noncanonical provider date")
    except (TypeError, ValueError):
        return {"status": "invalid_quote_date"}
    if reported > session:
        return {"status": "invalid_quote_date", "quote_date": reported}
    values = {}
    for key in ("open", "last", "high", "low", "volume", "amount"):
        item = latest.get(key)
        try:
            numeric = Decimal(str(item))
            values[key] = str(numeric) if numeric.is_finite() and numeric >= 0 else None
        except InvalidOperation:
            values[key] = None
    if values["last"] is None or Decimal(values["last"]) <= 0:
        return {"status": "invalid_price", "quote_date": reported}
    return {"status": ("previous_session" if reported < session else
                       "provider_degraded" if payload.get("stale") or payload.get("degraded") else "observed"),
            "quote_date": reported, "quote_time": None,
            "provider": payload.get("source") if isinstance(payload.get("source"), str) else None,
            "reported": values}


def collect(code, *, store=STORE, at=None, probe=False):
    if not isinstance(code, str) or not SYMBOL.fullmatch(code):
        raise ValueError("请传入单只沪深普通股代码，例如 sh600048")
    if at is None:
        at = now()
    elif at.utcoffset() is None:
        raise ValueError("取数时间必须带时区")
    else:
        at = at.astimezone(TZ)
    context = {"security": code, "requested_at": iso_ts(at), "purpose": "delayed_observation",
               "live_execution_eligible": False, "diagnostic_probe": probe, "endpoint": URL}
    blocked = None if probe else market_window(at)
    if blocked:
        return {**context, "status": blocked}
    attempt, blocked = _reserve(store, code, at)
    if blocked:
        return {**context, "status": blocked}
    try:
        with PoliteClient(timeout=8, max_retries=1) as client:
            response = client.get(URL, params={"code": code})
            result = (_quote(response.json(), at.date().isoformat()) if response.is_success else
                      {"status": "http_error", "http_status": response.status_code})
    except AccessBlocked:
        result = {"status": "source_blocked"}
    except (RuntimeError, ValueError) as exc:
        result = {"status": "source_failed", "detail": str(exc)}
    receipt = {**context, **result, "received_at": iso_ts(now())}
    _store_result(store, attempt, receipt)
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--code", required=True)
    parser.add_argument("--probe", action="store_true", help="只做一次来源连通性检查，仍受小时限频")
    args = parser.parse_args()
    try:
        receipt = collect(args.code, probe=args.probe)
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(receipt, ensure_ascii=False))
    return 0 if receipt["status"] in ("observed", "hourly_limit", "outside_trading_hours", "market_closed") else 2


if __name__ == "__main__":
    raise SystemExit(main())
