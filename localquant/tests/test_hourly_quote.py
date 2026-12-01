from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import sqlite3
from types import SimpleNamespace

from data_layer.http import AccessBlocked
from scripts import capture_hourly_quote as hourly
from store.timeutil import parse_ts


AT = parse_ts("2025-06-23T09:55:00.250000+08:00")


def test_limit_applies_across_process_entries_and_different_codes(tmp_path):
    store = tmp_path / "quotes.db"
    one = lambda code: hourly._reserve(store, code, AT)
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(one, ["sh600048", "sz000001"]))
    assert sum(identifier is not None for identifier, _ in results) == 1
    assert hourly._reserve(store, "sh600048", AT + timedelta(minutes=59, seconds=59.99))[1] == "hourly_limit"
    assert hourly._reserve(store, "sh600048", AT + timedelta(hours=1))[0] == 2


def test_restriction_is_saved_and_blocks_next_hour(monkeypatch, tmp_path):
    calls = []

    class Client:
        def __init__(self, **kwargs):
            assert kwargs["max_retries"] == 1

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def get(self, url, params):
            calls.append(params)
            raise AccessBlocked("429")

    monkeypatch.setattr(hourly, "PoliteClient", Client)
    monkeypatch.setattr(hourly, "market_window", lambda dt: None)
    store = tmp_path / "quotes.db"
    assert hourly.collect("sh600048", store=store, at=AT)["status"] == "source_blocked"
    assert hourly.collect("sz000001", store=store, at=AT + timedelta(hours=2))["status"] == "source_suspended"
    assert calls == [{"code": "sh600048"}]
    with sqlite3.connect(store) as db:
        assert db.execute("SELECT count(*) FROM attempts").fetchone()[0] == 1


def test_market_window_and_quote_age_have_distinct_statuses(monkeypatch):
    session = AT.date().isoformat()
    source = SimpleNamespace(verified=True, version="sample", calendar=SimpleNamespace(dates=[session]),
                             coverage=SimpleNamespace(verified_version=lambda *_: "sample"))
    monkeypatch.setattr(hourly, "load_calendar_source", lambda *_: source)
    assert hourly.market_window(AT) is None
    assert hourly.market_window(AT + timedelta(hours=2)) == "outside_trading_hours"
    assert hourly.market_window(AT + timedelta(days=1)) == "market_closed"
    source.verified = False
    assert hourly.market_window(AT) == "calendar_unverified"
    payload = {"ok": True, "data": [{"date": session, "last": "7.50"}, {"date": "2025-06-20", "last": "7.30"}]}
    assert hourly._quote(payload, session)["quote_time"] is None
    assert hourly._quote(payload, session)["status"] == "observed"
    assert hourly._quote({**payload, "stale": True}, session)["status"] == "provider_degraded"
    assert hourly._quote(payload, "2025-06-24")["status"] == "previous_session"
