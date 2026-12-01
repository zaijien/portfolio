from contextlib import closing

import pytest

from store.db import apply_migrations, connect
from strategies.security_history import identity_record, quote_record, reviewed_roster_record, roster_at, roster_record, save_evidence, security_state_at


CAPTURE = "2026-11-25T12:00:00+08:00"


def test_historical_versions_distinguish_missing_and_conflicting_members(tmp_path):
    with closing(connect(tmp_path / "history.db")) as db:
        apply_migrations(db)
        rows = [{"code": "sh.600555", "tradeStatus": "1", "code_name": "退市海创"}]
        first = roster_record("2022-07-06", rows, CAPTURE)
        digest = save_evidence(db, first)
        assert save_evidence(db, first) == digest
        assert roster_at(db, "2022-07-06")["sha256"] == digest
        assert roster_at(db, "2022-07-07")["status"] == "missing"
        assert roster_at(db, "2022-07-06", captured_through="2026-11-24T12:00:00+08:00")["status"] == "missing"
        save_evidence(db, roster_record("2022-07-06", [{**rows[0], "tradeStatus": "0"}],
                                        "2026-11-25T13:00:00+08:00"))
        assert roster_at(db, "2022-07-06")["status"] == "conflict"
        assert roster_at(db, "2022-07-06", captured_through=CAPTURE)["sha256"] == digest


def test_identity_retains_delisted_security_and_rejects_ambiguous_lookup():
    row = {"code": "sh.600555", "ipoDate": "2001-03-28", "outDate": "2022-07-13", "type": "1"}
    record = identity_record(row["code"], [row], CAPTURE)
    assert record["security_id"] == "sh.600555@2001-03-28"
    assert record["delist_date"] == "2022-07-13"
    with pytest.raises(ValueError):
        identity_record(row["code"], [row, row], CAPTURE)


def test_reviewed_roster_is_visible_only_after_publication_and_carries_historical_st(tmp_path):
    with closing(connect(tmp_path / "history.db")) as db:
        apply_migrations(db)
        rows = [{"code": "sh.600555", "tradeStatus": "1"}]
        save_evidence(db, roster_record("2022-07-06", rows, CAPTURE))
        reviewed = reviewed_roster_record("2022-07-06", rows, CAPTURE,
            published_at="2022-07-07T10:00:00+08:00", source_url="https://www.sse.com.cn/example",
            review_note="fixture publication confirmation")
        digest = save_evidence(db, reviewed)
        save_evidence(db, quote_record("sh.600555", [{"code": "sh.600555", "date": "2022-07-06",
            "isST": "1", "tradestatus": "1"}], "2022-07-06", "2022-07-06", CAPTURE))
        early = security_state_at(db, "600555", "2022-07-06")
        assert early["membership"] == "unknown"
        state = security_state_at(db, "600555", "2022-07-06", "2022-07-07T10:00:00+08:00")
        assert state["roster_sha256"] == digest and state["risk_warning"] is True


def test_archived_quote_is_used_before_cloud_gap_fill(tmp_path, monkeypatch):
    from strategies import research_quotes
    from quant import market_snapshot
    db_path = tmp_path / "history.db"
    session = "2022-07-06"
    row = {field: "1" for field in market_snapshot.BAR_COLUMNS}
    row.update(date=session, code="sh.600555", tradestatus="1")
    with closing(connect(db_path)) as db:
        apply_migrations(db)
        digest = save_evidence(db, quote_record("sh.600555", [row], session, session, CAPTURE))
    symbol = "1.600555"
    missing = {"bars": [], "missing_dates": [session]}
    captured = []
    monkeypatch.setattr(research_quotes, "_read", lambda *args: missing)
    monkeypatch.setattr(research_quotes, "_download", lambda fetch, symbol, gap, archived_source:
        captured.append((fetch(None, None, None), symbol, gap, archived_source)))
    monkeypatch.setattr(research_quotes, "prepare_quotes", lambda *args: {symbol: missing})
    research_quotes.prepare_historical_quotes(db_path, [symbol], [session])
    assert captured == [([row], symbol, [session], {"fetched_at": CAPTURE, "history_evidence_sha256": digest})]
