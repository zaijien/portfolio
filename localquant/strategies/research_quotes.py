"""Fill verified historical research quote gaps before the workbench freezes inputs."""

import json
import re
from contextlib import closing
from datetime import date
from hashlib import sha256
from itertools import groupby
from math import isclose
from threading import Lock

import pandas as pd

from agents.strategy_research import save_report
from data_layer.sources.baostock_daily import daily_session
from quant import market, market_snapshot
from store.timeutil import iso_ts, now


_DOWNLOAD_LOCK = Lock()
_PRICE_ROUNDING_TOLERANCE = 0.005000001


def archive_response(directory, response: dict) -> str:
    digest = sha256(json.dumps(response, sort_keys=True, ensure_ascii=False,
                               allow_nan=False).encode("utf-8")).hexdigest()
    try:
        save_report(directory / "responses" / f"{digest}.json", response)
    except FileExistsError:
        pass
    return digest


def provider_symbol(symbol: str) -> str:
    if re.fullmatch(r"1\.\d{6}", symbol):
        return "sh." + symbol[2:]
    if re.fullmatch(r"0\.\d{6}", symbol):
        return "sz." + symbol[2:]
    raise ValueError(f"BaoStock 日线未配置证券标识 {symbol}")


def _read(symbol: str, days: list[str]) -> dict:
    local = market_snapshot._read_bars(symbol, days, combine=True)
    fallback = market_snapshot._read_bars(symbol, days, combine=True,
                                          cache_dir=market.CACHE_DIR / "baostock-research")
    if not fallback["bars"]:
        return _with_suspensions(symbol, local)
    primary = {row["date"]: row for row in local["bars"]}
    secondary = {row["date"]: row for row in fallback["bars"]}
    conflicts = sorted(day for day in primary.keys() & secondary.keys() if any(
        not isclose(primary[day][field], secondary[day][field], rel_tol=0,
                    abs_tol=_PRICE_ROUNDING_TOLERANCE) for field in ("open", "high", "low", "close")
    ))
    quotes = {**secondary, **primary}
    for day in conflicts:
        del quotes[day]
    parts = []
    for series, chosen_days in ((local, set(primary) - set(conflicts)),
                                (fallback, set(secondary) - set(primary))):
        for part in (series["source"] or {}).get("parts", []):
            dates = sorted(set(part["dates"]) & chosen_days)
            if dates:
                parts.append({**part, "dates": dates})
    result = {"bars": [quotes[day] for day in sorted(quotes)],
              "missing_dates": sorted(set(days) - quotes.keys()),
              "source": {**parts[0], "parts": parts} if parts else None}
    if conflicts:
        result["conflict_dates"] = conflicts
    return _with_suspensions(symbol, result)


def _with_suspensions(symbol: str, result: dict) -> dict:
    unavailable = set(result["missing_dates"]) - set(result.get("conflict_dates", []))
    if not unavailable:
        return result
    directory = market.CACHE_DIR / "baostock-research"
    proofs = []
    for path in sorted(directory.glob(f"{symbol.replace('.', '_')}_*_suspensions.json")):
        try:
            record = json.loads(path.read_bytes())
            if record["secid"] == symbol and record["provider"] == "baostock":
                dates = sorted(unavailable.intersection(record["dates"]))
                if dates:
                    proofs.append({**record, "dates": dates, "file": path.name})
        except (OSError, ValueError, KeyError, TypeError):
            continue
    if proofs:
        result["confirmed_suspensions"] = sorted({day for proof in proofs for day in proof["dates"]})
        result["suspension_evidence"] = proofs
    return result


def _download(fetch, symbol: str, gap: list[str], *, archived_source: dict | None = None) -> None:
    qualified = provider_symbol(symbol)
    code = qualified[3:]
    begin, end = gap[0], gap[-1]
    request_code = code if qualified.startswith("sh.") else qualified
    rows = fetch(request_code, date.fromisoformat(begin), date.fromisoformat(end))
    expected = set(gap)
    directory = market.CACHE_DIR / "baostock-research"
    source = dict(archived_source or {"fetched_at": iso_ts(now())})
    response = {"provider": "baostock", "symbol": qualified, "dates": gap, "rows": rows, **source}
    source["response_sha256"] = archive_response(directory, response)
    if any(row.get("code") != qualified or row.get("date") not in expected for row in rows):
        raise ValueError(f"{code} 返回了其他股票或未核验日期的日线")
    if len({row["date"] for row in rows}) != len(rows):
        raise ValueError(f"{code} 来源返回重复交易日")
    allowed_statuses = {"0", "1", ""} if symbol == market.INDEX_SECID else {"0", "1"}
    if any(row.get("tradestatus") not in allowed_statuses for row in rows):
        raise ValueError(f"{code} 来源返回未知交易状态")
    suspensions = sorted(row["date"] for row in rows if row["tradestatus"] == "0")
    start_key, end_key = market.to_compact(begin), market.to_compact(end)
    if suspensions and symbol != market.INDEX_SECID:
        evidence = directory / f"{symbol.replace('.', '_')}_{start_key}_{end_key}_suspensions.json"
        try:
            save_report(evidence, {"provider": "baostock", "secid": symbol, "dates": suspensions,
                                   **source})
        except FileExistsError:
            pass
    tradable = [row for row in rows if row["tradestatus"] == "1" or
                (symbol == market.INDEX_SECID and row["tradestatus"] == "")]
    if not tradable:
        return
    tradable.sort(key=lambda row: row["date"])
    frame = pd.DataFrame(tradable, columns=market_snapshot.BAR_COLUMNS)
    for field in market_snapshot.BAR_COLUMNS[1:]:
        frame[field] = pd.to_numeric(frame[field], errors="coerce")
    reference = pd.to_numeric(pd.Series([row.get("preclose") for row in tradable]), errors="coerce")
    frame["reference_close"] = reference.where(reference.between(0, float("inf"), inclusive="neither"))
    frame["risk_warning"] = pd.array(
        [{"1": True, "0": False}.get(row.get("isST")) for row in tradable], dtype="boolean",
    )
    if issue := market._invalid_bars(frame, start_key, end_key):
        raise ValueError(f"{code} 日线校验失败（{issue}）")
    if not frame["volume"].between(0, float("inf"), inclusive="left").all():
        raise ValueError(f"{code} 日线校验失败（invalid_volume）")
    frame.attrs[market.MARKET_PROVENANCE] = {
        "status": "recorded", "schema_version": 1, "provider": "baostock", "secid": symbol,
        "period": "daily", "adjust": 0, **source, "data_version": market._data_version(frame),
        "requested_start": start_key, "requested_end": end_key,
    }
    directory.mkdir(parents=True, exist_ok=True)
    market._write_cached(frame, directory / f"{symbol.replace('.', '_')}_{start_key}_{end_key}_fqt0.parquet")


def read_cached_quotes(symbols: list[str], days: list[str]) -> dict[str, dict]:
    return {symbol: _read(symbol, days) for symbol in symbols}


def prepare_quotes(symbols: list[str], days: list[str], *, conflicts: dict | None = None) -> dict[str, dict]:
    with _DOWNLOAD_LOCK:
        results = read_cached_quotes(symbols, days)
        gaps_by_symbol = {symbol: set(info["missing_dates"]) - set(info.get("conflict_dates", []))
                          - set(info.get("confirmed_suspensions", [])) - set((conflicts or {}).get(symbol, ()))
                          for symbol, info in results.items()}
        missing = [symbol for symbol in symbols if gaps_by_symbol[symbol]]
        if not missing:
            return results
        pending = set(missing)
        try:
            with daily_session() as fetch:
                for symbol in missing:
                    gaps = gaps_by_symbol[symbol]
                    errors = []
                    for needed, group in groupby(days, key=gaps.__contains__):
                        if not needed:
                            continue
                        span = list(group)
                        try:
                            _download(fetch, symbol, span)
                        except (KeyError, OSError, RuntimeError, ValueError) as exc:
                            errors.append({"start": span[0], "end": span[-1], "reason": str(exc)})
                    results[symbol] = {**_read(symbol, days), "download_errors": errors,
                                       "download_error": errors[0]["reason"] if errors else None}
                    pending.remove(symbol)
        except (ImportError, OSError, RuntimeError) as exc:
            for symbol in pending:
                results[symbol]["download_error"] = str(exc)
        return results


def prepare_historical_quotes(database, symbols: list[str], days: list[str]) -> dict[str, dict]:
    """Populate quote gaps from preserved unadjusted history before requesting new data."""
    from store.db import connect
    from strategies.security_history import versions

    conflicts = {}
    if database.is_file():
        with _DOWNLOAD_LOCK, closing(connect(database, readonly=True)) as db:
            for symbol in symbols:
                if symbol == market.INDEX_SECID:
                    continue
                code = provider_symbol(symbol)
                records = versions(db, "daily_quotes", code)
                selected, inconsistent = {}, set()
                local = _read(symbol, days)
                local_rows = {row["date"]: row for row in local["bars"]}
                expected = set(days)
                for record in records:
                    source = record["record"]
                    for row in source["rows"]:
                        day = row["date"]
                        if day not in expected or not set(market_snapshot.BAR_COLUMNS) <= row.keys():
                            continue
                        previous = selected.get(day)
                        if previous and previous[0] != row:
                            inconsistent.add(day)
                        if day in local_rows and (row.get("tradestatus") == "0" or (
                            row.get("tradestatus") == "1" and any(
                                not isclose(float(row[field]), local_rows[day][field], rel_tol=0,
                                            abs_tol=_PRICE_ROUNDING_TOLERANCE)
                                for field in ("open", "high", "low", "close")
                            )
                        )):
                            inconsistent.add(day)
                        selected[day] = (row, record["sha256"], source["captured_at"])
                conflicts[symbol] = inconsistent
                gaps = set(local["missing_dates"]) - set(local.get("conflict_dates", [])) - inconsistent
                gaps -= set(local.get("confirmed_suspensions", []))
                usable = {day: selected[day] for day in gaps & selected.keys()}
                for key, group in groupby(days, key=lambda day: usable[day][1] if day in usable else None):
                    if key is None:
                        continue
                    span = list(group)
                    rows = [usable[day][0] for day in span]
                    try:
                        _download(lambda *_: rows, symbol, span, archived_source={
                            "fetched_at": usable[span[0]][2], "history_evidence_sha256": key})
                    except (KeyError, OSError, ValueError):
                        continue
    results = (prepare_quotes(symbols, days, conflicts=conflicts) if any(conflicts.values())
               else prepare_quotes(symbols, days))
    for symbol, inconsistent in conflicts.items():
        if inconsistent:
            result = results[symbol]
            result["bars"] = [row for row in result["bars"] if row["date"] not in inconsistent]
            result["conflict_dates"] = sorted(set(result.get("conflict_dates", [])) | inconsistent)
            result["missing_dates"] = sorted(set(result["missing_dates"]) | inconsistent)
    return results
