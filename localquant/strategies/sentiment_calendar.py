"""Independently checked observed calendar for sentiment studies."""

from datetime import date, timedelta
import json
from pathlib import Path

from agents.strategy_research import save_report
from quant.calendar_source import SSE, VERIFIED, CalendarSource, load_calendar_source
from quant.coverage import CoverageManifest, CoverageSpan, dates_sha256
from quant.market import Calendar
from quant.sse_schedule import SSE_NOTICES, scheduled_session


START = date(2026, 1, 1)


def _expected(end: date) -> list[str]:
    span = (end - START).days
    return [(START + timedelta(days=i)).isoformat() for i in range(span + 1)
            if scheduled_session(START + timedelta(days=i))]


def load_sentiment_calendar(root: Path) -> CalendarSource:
    published = max((root / "calendar").glob("sse-observed-through-*.json"), default=None)
    if published is None:
        return load_calendar_source(SSE)
    report = json.loads(published.read_bytes())
    expected = _expected(date.fromisoformat(report["end"]))
    observed = report["dates"]
    version = dates_sha256(observed)
    if not observed or observed != expected or version != report["sha256"]:
        raise ValueError("情绪研究交易日历与公告安排或存档指纹不一致")
    coverage = CoverageManifest(
        calendar_id=SSE, calendar_version=version, manifest_version=4, source_secid="1.000001",
        spans=(CoverageSpan(start=START.isoformat(), end=report["end"], status="verified_complete",
                            dates_sha256=version, trading_days=len(observed)),),
    )
    return CalendarSource(SSE, VERIFIED, Calendar(observed), version, coverage)


def check_observed(root: Path, index_dates, *, through: date, source_record: str) -> Path | None:
    notice = SSE_NOTICES.get(through.year)
    if notice is None:
        return None
    previous = load_sentiment_calendar(root)
    dates = set(index_dates)
    if previous.calendar is not None:
        dates.update(previous.calendar.dates)
    date_range = sorted(day for day in dates if START.isoformat() <= day <= through.isoformat())
    if date_range != _expected(through):
        return None
    path = root / "calendar" / f"sse-observed-through-{through}.json"
    if not path.exists():
        save_report(path, {
            "start": START.isoformat(), "end": through.isoformat(), "dates": date_range,
            "sha256": dates_sha256(date_range), "notice_id": notice[0], "notice_url": notice[1],
            "previous_observed_version": previous.version, "new_source_record": source_record,
        })
    return path
