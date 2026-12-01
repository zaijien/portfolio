"""Announced SSE schedule, separate from independently observed index sessions."""

from datetime import date, timedelta

NOTICE_URL = "https://www.sse.com.cn/disclosure/announcement/general/c/c_20251222_10802507.shtml"
NOTICE_ID = "上证公告〔2025〕45号"
HOLIDAYS_2026 = (
    ("2026-01-01", "2026-01-03"), ("2026-02-15", "2026-02-23"),
    ("2026-04-04", "2026-04-06"), ("2026-05-01", "2026-05-05"),
    ("2026-06-19", "2026-06-21"), ("2026-09-25", "2026-09-27"), ("2026-10-01", "2026-10-07"),
)
SSE_NOTICES = {2026: (NOTICE_ID, NOTICE_URL, HOLIDAYS_2026)}


def scheduled_session(day: date) -> bool:
    notice = SSE_NOTICES.get(day.year)
    value = day.isoformat()
    return notice is not None and day.weekday() < 5 and not any(
        start <= value <= end for start, end in notice[2]
    )


def scheduled_after(day: date) -> str | None:
    if day.year not in SSE_NOTICES:
        return None
    candidate = day + timedelta(days=1)
    while candidate.year in SSE_NOTICES:
        if scheduled_session(candidate):
            return candidate.isoformat()
        candidate += timedelta(days=1)
    return None
