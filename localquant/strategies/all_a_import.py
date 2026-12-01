"""Prepare requested daily quotes before freezing an all-A evidence package."""

from collections import defaultdict
from itertools import groupby
import json
from pathlib import Path

from strategies.all_a_evidence import BenchmarkRequest, CalendarEvidence, EvidenceSet, Quote, closing_evidence_visible
from strategies.bse_quotes import bse_quotes
from strategies.research_quotes import prepare_historical_quotes, read_cached_quotes


def with_local_calendars(data: EvidenceSet, scope: BenchmarkRequest) -> EvidenceSet:
    year = scope.start[:4]
    if year != scope.end[:4]:
        return data
    source = Path(__file__).resolve().parents[1] / "data" / "coverage" / "all_a" / f"{year}.json"
    if not source.is_file():
        return data
    calendars = {market: CalendarEvidence.model_validate(row) for market, row in json.loads(source.read_bytes()).items()}
    return data.model_copy(update={"calendars": calendars | data.calendars})


def complete_quotes(data: EvidenceSet, scope: BenchmarkRequest, history_db: Path, *, download: bool,
                    progress=None) -> tuple[EvidenceSet, list[dict]]:
    """Resolve eligible dates with publication evidence, preserving each local cache source."""
    if not data.quote_requests:
        return data, []
    cutoff = scope.cutoff_time
    quotes = {key: daily.copy() for key, daily in data.quotes.items()}
    by_exchange = defaultdict(dict)
    for key, requests in data.quote_requests.items():
        security = data.securities[key]
        calendar = data.calendars.get(security.exchange)
        if calendar is None:
            continue
        warmup = [day for day in calendar.sessions if day < scope.start][-60:]
        earliest = warmup[0] if warmup else scope.start
        open_days = set(calendar.sessions)
        for session, evidence in requests.items():
            if (session not in open_days or not max(earliest, security.list_date) <= session <= scope.end
                    or session in quotes.get(key, {}) or not closing_evidence_visible(evidence, session, cutoff)):
                continue
            if security.trading_ended(session, cutoff):
                continue
            state = data.statuses.get(key, {}).get(session)
            if not state or not state.evidence.visible(session, cutoff) or state.suspended:
                continue
            aliases = [a for a in security.aliases if a.effective <= session and a.evidence.visible(session, cutoff)]
            code = max(aliases, key=lambda row: row.effective).code if aliases else security.code
            by_exchange[security.exchange].setdefault(key, {}).setdefault(code, []).append(session)

    issues = []
    for exchange, requests in sorted(by_exchange.items()):
        if progress:
            progress(exchange)
        prefix = "1" if exchange == "SSE" else "0"
        calendar_index = {day: index for index, day in enumerate(data.calendars[exchange].sessions)}
        for key, aliases in sorted(requests.items()):
            bse_mapping = data.securities[key].bse_quote_code if exchange == "BSE" else None
            if exchange == "BSE" and (bse_mapping is None or not bse_mapping.code.startswith("920")):
                issues.append({"check": "quote_provider_mapping_unavailable", "market": exchange, "security": key})
                continue
            for code, dates in sorted(aliases.items()):
                symbol = f"{prefix}.{code}"
                for _, group in groupby(enumerate(sorted(dates)), key=lambda row: calendar_index[row[1]] - row[0]):
                    segment = [day for _, day in group]
                    if bse_mapping:
                        result = bse_quotes(bse_mapping.code, segment, download=download)
                    else:
                        result = (prepare_historical_quotes(history_db, [symbol], segment) if download
                                  else read_cached_quotes([symbol], segment))[symbol]
                    parts = {date: source for source in (result["source"] or {}).get("parts", [])
                             for date in source["dates"] if source.get("provenance")}
                    for row in result["bars"]:
                        session = row["date"]
                        source = parts.get(session)
                        if source is None or row.get("volume") is None:
                            issues.append({"check": "quote_capture_unverified", "security": key, "date": session})
                            continue
                        quotes.setdefault(key, {})[session] = Quote(
                            open=row["open"], high=row["high"], low=row["low"], close=row["close"], volume=row["volume"],
                            evidence=data.quote_requests[key][session],
                            capture={**{field: source[field] for field in ("secid", "cache_sha256", "provenance")},
                                     **({"bse_quote_mapping": bse_mapping.model_dump(mode="json")} if bse_mapping else {})},
                        )
                    issues.extend({"check": "quote_download_segment_failed", "security": key, **error}
                                  for error in result.get("download_errors", []))
                    if result.get("download_error") and not result.get("download_errors"):
                        issues.append({"check": "quote_download_failed", "security": key, "reason": result["download_error"]})
                    issues.extend({"check": "quote_source_conflict", "security": key, "date": session}
                                  for session in result.get("conflict_dates", []))
    return data.model_copy(update={"quotes": quotes}), issues
