import sqlite3

import pytest

from agents.news_agent import to_report
from store.repo import latest_prediction_run


def test_late_prediction_is_excluded_even_when_run_id_is_explicit():
    with sqlite3.connect(":memory:") as db:
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE event(event_id, event_type, stock_code, publish_date, source_url, publish_time);
            INSERT INTO event VALUES ('e', 'test', '603386', '2025-06-11', NULL, NULL);
            CREATE TABLE prediction(event_id, run_id, prediction_id, information_cutoff_at, as_of, created_at);
            INSERT INTO prediction VALUES ('e', 'later', 'p1', '2025-06-11T18:00:00+08:00', NULL,
                                           '2026-11-20T06:47:15+08:00');
            INSERT INTO prediction VALUES ('e', 'earlier', 'p2', '2025-06-11T18:00:00+08:00', NULL,
                                           '2025-06-12T08:59:59+08:00');
        """)
        cutoff = "2025-06-12T09:00:00+08:00"
        assert latest_prediction_run(db, "e", cutoff) == "earlier"
        with pytest.raises(ValueError, match="截止时间前"):
            to_report(db, "e", as_of=cutoff, run_id="later")
