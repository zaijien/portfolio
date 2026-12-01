from datetime import date, timedelta
from hashlib import sha256
import json
import sqlite3

from store.timeutil import parse_ts
from strategies import announcement_replay, research_archive
from strategies.weekly_research import Bar, ReplayData, Signal


def test_reconstruction_uses_only_prepublication_bars_and_separate_timestamps(tmp_path, monkeypatch):
    path = tmp_path / "events.db"
    with sqlite3.connect(path) as db:
        db.execute("""CREATE TABLE event(event_id, stock_code, publish_date, publish_time, publish_time_precision,
            ingest_time, timestamp_confidence, source, source_url, raw_path, raw_sha256, revision_no)""")
        db.executemany(
            "INSERT INTO event VALUES (?, '600001', ?, ?, ?, '2026-11-17T10:00:00+08:00', "
            "0.5, 'cninfo', 'https://example.com/notice', 'original.pdf', 'digest', 0)",
            [
                ("eligible", "2025-02-12", "2025-02-12T10:00:00+08:00", "minute"),
                ("too_late", "2025-02-14", "2025-02-14T14:45:00+08:00", "minute"),
                ("date_only", "2025-02-13", None, "day"),
            ],
        )
    dates = [date(2025, 2, 3) + timedelta(days=idx) for idx in range(26)]
    days = [day.isoformat() for day in dates if day.weekday() < 5]
    bars = {day: Bar(10, 10) for day in days}
    bars["2025-02-12"] = Bar(20, 20)
    recorded = Signal("recorded", "600001", parse_ts("2025-02-12T09:00:00+08:00"), 1, "live")
    data = ReplayData(days, {"600001": bars}, bars, [recorded], [])
    calls = []

    def replay(adapter, event, available, window, context):
        calls.append(event["event_id"])
        assert available == parse_ts("2025-02-12T10:30:00+08:00")
        assert context == {"last_session": "2025-02-11", "stock_return_5d": 0, "index_return_5d": 0}
        assert window == ["2025-02-13", "2025-02-14", "2025-02-17", "2025-02-18", "2025-02-19"]
        return {"direction": "down", "generated_at": "2026-11-22T13:00:00+08:00"}

    monkeypatch.setattr(announcement_replay, "reconstruct", replay)
    reconstructed, coverage = announcement_replay.with_announcement_replay(
        path, data, {"announcements": {"eligible_signals": 1}}, start="2025-02-10", end="2025-02-28", adapter=None,
    )
    assert calls == ["eligible"]
    assert data.announcements == [recorded]
    assert [signal.id for signal in reconstructed.announcements] == ["replay:eligible"]
    assert coverage["announcement_mode"] == "historically_reconstructed"
    assert coverage["announcements"]["audit"][0]["generated_at"].startswith("2026")
    assert {row["event_id"]: row["reason"] for row in coverage["announcements"]["excluded"]} == {
        "too_late": "outside_weekly_execution_window", "date_only": "missing_minute_timestamp",
    }


def test_task_archives_one_copy_of_original_for_used_inputs(tmp_path, monkeypatch):
    originals = tmp_path / "originals"
    originals.mkdir()
    original = originals / "source.pdf"
    content = b"%PDF-1.4\ntest evidence"
    original.write_bytes(content)
    fingerprint = sha256(content).hexdigest()
    monkeypatch.setattr(research_archive, "ARCHIVE", originals)
    path = tmp_path / "events.db"
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE event(event_id, source_url, publish_date, publish_time, publish_time_precision, raw_path, raw_sha256);
            CREATE TABLE prediction(prediction_id, event_id);
            INSERT INTO prediction VALUES ('s1', 'e'), ('s2', 'e');
        """)
        db.execute("INSERT INTO event VALUES ('e', 'https://example.com', '2025-02-12', ?, 'minute', ?, ?)",
                   ("2025-02-12T10:00:00+08:00", str(original), fingerprint))
    signals = [Signal(key, "600001", parse_ts("2025-02-12T15:00:00+08:00"), 1, "e/version")
               for key in ("s1", "s2")]
    task = tmp_path / "task" / "announcements"
    research_archive.archive_announcements(path, task, signals, {"announcements": {"eligible_signals": 2}})
    archived, = task.glob("*.pdf")
    assert archived.read_bytes() == content
    manifest = json.loads((task / "index.json").read_bytes())
    assert [row["file"] for row in manifest["signals"]] == [archived.name] * 2
    assert original.read_bytes() == content
