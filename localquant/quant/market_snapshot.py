"""Immutable event snapshots and read-only replay from local daily bars."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from io import BytesIO
from pathlib import Path

import pandas as pd

from quant import market
from quant.calendar_source import load_calendar_source, market_of
from store.timeutil import iso_ts, now, parse_ts

SNAPSHOT_DIR = market.CACHE_DIR.parents[1] / "snapshots" / "events"
BAR_COLUMNS = ["date", "open", "high", "low", "close", "volume"]


def snapshot_path(event_id: str, run_key: str, directory=None) -> Path:
    key = hashlib.sha256(json.dumps([event_id, run_key]).encode()).hexdigest()
    return (SNAPSHOT_DIR if directory is None else directory) / f"{key}.json"


def read_snapshot(event_id: str, run_key: str) -> dict | None:
    path = snapshot_path(event_id, run_key)
    return json.loads(path.read_bytes()) if path.is_file() else None


def _read_bars(symbol: str, days: list[str], *, combine: bool = False, cache_dir: Path | None = None) -> dict:
    if not days:
        return {"bars": [], "missing_dates": [], "source": None}
    wanted = set(days)
    best = []
    evidence = None
    sources = []
    remaining = wanted.copy()
    directory = market.CACHE_DIR if cache_dir is None else cache_dir
    for path in sorted(directory.glob(f"{symbol.replace('.', '_')}_*_fqt0.parquet")):
        _, _, start, end, _ = path.stem.split("_")
        if start > market.to_compact(days[-1]) or end < market.to_compact(days[0]):
            continue
        try:
            data = path.read_bytes()
            frame = pd.read_parquet(BytesIO(data))
        except (OSError, ValueError):
            continue
        if frame.empty or "volume" not in frame or market._invalid_bars(frame, start, end):
            continue
        provenance = market._recorded_provenance(frame, {
            "secid": symbol, "period": "daily", "adjust": 0, "requested_start": start, "requested_end": end,
        })
        frame["date"] = frame["date"].astype(str)
        auxiliary = ["reference_close", "risk_warning"]
        verified_fields = [name for name in auxiliary if name in frame] if provenance else []
        selected = frame.loc[frame["date"].isin(remaining if combine else wanted), BAR_COLUMNS + verified_fields].copy()
        selected["volume"] = pd.to_numeric(selected["volume"], errors="coerce").where(lambda value: value >= 0)
        if not selected.empty and (combine or len(selected) > len(best)):
            found = json.loads(selected.to_json(orient="records", double_precision=15))
            evidence = {
                "secid": symbol, "cache_file": path.name, "cache_sha256": hashlib.sha256(data).hexdigest(),
                "recorded_provenance": market.market_data_version(frame),
            }
            if provenance:
                evidence["provenance"] = provenance
            if combine:
                best.extend(found)
                dates = selected["date"].tolist()
                remaining.difference_update(dates)
                sources.append({**evidence, "dates": dates})
            else:
                best = found
        if len(best) == len(wanted):
            break
    if combine and sources:
        evidence = {**sources[0], "parts": sources}
        best.sort(key=lambda row: row["date"])
    return {"bars": best, "missing_dates": sorted(wanted - {row["date"] for row in best}), "source": evidence}


def _metrics(series: dict) -> dict:
    bars = series["bars"]
    values = {}
    if series["missing_dates"]:
        return values
    for sessions in (5, 20):
        if len(bars) > sessions:
            values[f"return_{sessions}d"] = bars[-1]["close"] / bars[-sessions - 1]["close"] - 1
    if len(bars) >= 20 and all(row["volume"] is not None for row in bars[-20:]):
        previous = sum(row["volume"] for row in bars[-20:-5]) / 15
        if previous:
            values["volume_5_vs_15"] = (sum(row["volume"] for row in bars[-5:]) / 5) / previous
    return values


def prepare_snapshot(event: dict, cutoff_at: str, *, kind: str) -> dict:
    number = event["stock_code"]
    if market_of(number) != "SSE":
        raise ValueError("首版仅支持已核验的上交所日线")
    cutoff = parse_ts(cutoff_at)
    limit = min(event["publish_date"], cutoff.date().isoformat())
    source = load_calendar_source("SSE")
    if not source.verified:
        raise ValueError("上交所交易日历未核验")
    eligible = [
        day for day in source.calendar.dates if day < limit
        and source.coverage.verified_version(day, limit, source.version)
    ][-21:]
    if not eligible:
        raise ValueError("没有可核验的公告前日线区间")
    stock = _read_bars(market.secid(number), eligible)
    benchmark = _read_bars(market.INDEX_SECID, eligible)
    if not stock["bars"] or not benchmark["bars"]:
        raise ValueError("本机缺少个股或上证指数公告前日线")
    return {
        "schema_version": 1, "event_id": event["event_id"], "stock_code": number,
        "kind": kind, "captured_at": iso_ts(now()), "publication_date": event["publish_date"],
        "used_in_prediction": False,
        "information_cutoff_at": iso_ts(cutoff), "last_eligible_session": eligible[-1],
        "calendar_version": source.coverage.verified_version(eligible[0], limit, source.version),
        "stock": {**stock, "metrics": _metrics(stock)}, "benchmark": {**benchmark, "metrics": _metrics(benchmark)},
    }


def capture_snapshot(event: dict, run_key: str, window: dict) -> dict:
    existing = read_snapshot(event["event_id"], run_key)
    if existing is not None:
        return existing
    snapshot = prepare_snapshot(event, window["information_cutoff_at"], kind="reconstructed")
    return save_snapshot({**snapshot, "run_key": run_key})


def save_snapshot(snapshot: dict) -> dict:
    path = snapshot_path(snapshot["event_id"], snapshot["run_key"])
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", delete=False, dir=path.parent) as temporary:
        temp_path = Path(temporary.name)
        try:
            json.dump(snapshot, temporary, ensure_ascii=False, allow_nan=False, indent=2)
            temporary.close()
            # Publish a complete file and refuse to replace an existing snapshot.
            os.link(temp_path, path)
        except FileExistsError:
            return json.loads(path.read_bytes())
        finally:
            temporary.close()
            temp_path.unlink(missing_ok=True)
    return snapshot


def replay_window(stock_code: str, window: dict, *, as_of: str | None = None) -> dict:
    start, end = window.get("start"), window.get("end")
    if window.get("status") != "valid" or not start or not end:
        return {"status": "unavailable", "bars": []}
    source = load_calendar_source("SSE")
    if market_of(stock_code) != "SSE" or not source.verified or not source.coverage.verified_version(
        start, end, source.version,
    ):
        return {"status": "unavailable", "bars": []}
    closed_through = market.daily_data_end(as_of or iso_ts(now())).isoformat()
    days = [day for day in source.calendar.dates if start <= day <= min(end, closed_through)]
    pending = [day for day in source.calendar.dates if start <= day <= end and day > closed_through]
    if not days and pending:
        return {"status": "pending", "start": start, "end": end, "bars": []}
    series = _read_bars(market.secid(stock_code), days)
    status = "missing" if not series["bars"] else "partial" if series["missing_dates"] or pending else "complete"
    return {"status": status, "start": start, "end": end, **series}
