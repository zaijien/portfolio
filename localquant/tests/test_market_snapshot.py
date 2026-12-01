from types import SimpleNamespace

import pandas as pd

from quant import market, market_snapshot as snapshots
from strategies import research_quotes


def test_baostock_suspension_evidence_survives_without_a_tradable_bar(tmp_path, monkeypatch):
    monkeypatch.setattr(market, "CACHE_DIR", tmp_path)
    symbol = "1.603386"
    suspended, missing = "2025-06-10", "2025-06-11"
    research_quotes._download(
        lambda *args: [{"code": "sh.603386", "date": suspended, "tradestatus": "0"}],
        symbol, [suspended, missing],
    )
    outcome = research_quotes.read_cached_quotes([symbol], [suspended, missing])[symbol]
    assert outcome["bars"] == []
    assert outcome["missing_dates"] == [suspended, missing]
    assert outcome["confirmed_suspensions"] == [suspended]
    assert outcome["suspension_evidence"][0]["provider"] == "baostock"


def test_saved_snapshot_is_immutable(tmp_path, monkeypatch):
    monkeypatch.setattr(snapshots, "SNAPSHOT_DIR", tmp_path)
    first = {"event_id": "event", "run_key": "news:run", "stock": {"bars": [{"close": 10}]}}
    second = {**first, "stock": {"bars": [{"close": 12}]}}
    assert snapshots.save_snapshot(first) == first
    assert snapshots.save_snapshot(second) == first
    assert snapshots.read_snapshot("event", "news:run") == first
    assert len(list(tmp_path.iterdir())) == 1


def test_read_bars_clips_range_and_reports_missing_dates(tmp_path, monkeypatch):
    monkeypatch.setattr(market, "CACHE_DIR", tmp_path)
    pd.DataFrame([
        {"date": f"2025-06-{day:02}", "open": 10, "high": 13, "low": 9, "close": close, "volume": 100}
        for day, close in ((10, 10), (11, 11), (13, 12))
    ]).to_parquet(tmp_path / "1_688061_20250610_20250613_fqt0.parquet")
    result = snapshots._read_bars("1.688061", ["2025-06-11", "2025-06-12"])
    assert [row["date"] for row in result["bars"]] == ["2025-06-11"]
    assert result["missing_dates"] == ["2025-06-12"]
    assert result["source"]["secid"] == "1.688061"
    assert snapshots._metrics(result) == {}


def test_replay_shows_only_closed_daily_bars(monkeypatch):
    days = ["2025-06-10", "2025-06-11"]
    calendar = SimpleNamespace(verified=True, version="test", calendar=SimpleNamespace(dates=days),
                               coverage=SimpleNamespace(verified_version=lambda *args: "test"))
    monkeypatch.setattr(snapshots, "load_calendar_source", lambda *args: calendar)
    monkeypatch.setattr(snapshots, "_read_bars", lambda _, sessions: {
        "bars": [{"date": day} for day in sessions], "missing_dates": [], "source": None,
    })
    window = {"start": days[0], "end": days[-1], "status": "valid"}
    cases = [("2025-06-10T14:59:59+08:00", "pending", []),
             ("2025-06-11T14:59:59+08:00", "partial", days[:1]),
             ("2025-06-11T15:00:00+08:00", "complete", days)]
    for stamp, status, expected in cases:
        replay = snapshots.replay_window("688061", window, as_of=stamp)
        assert replay["status"] == status
        assert [row["date"] for row in replay["bars"]] == expected


def test_mixed_quote_sources_keep_provenance_and_quarantine_conflicting_days(tmp_path, monkeypatch):
    monkeypatch.setattr(market, "CACHE_DIR", tmp_path)
    days = ["2025-06-10", "2025-06-11", "2025-06-12"]
    symbol = "1.688061"

    def write(directory, provider, start, end, closes):
        directory.mkdir(exist_ok=True)
        frame = pd.DataFrame([{"date": day, "open": 10.0, "high": 13.0, "low": 9.0,
                               "close": close, "volume": 100} for day, close in closes.items()])
        if provider == "baostock":
            frame["reference_close"] = 10.0
            frame["risk_warning"] = pd.array([True] * len(frame), dtype="boolean")
        frame.attrs[market.MARKET_PROVENANCE] = {
            "status": "recorded", "schema_version": 1, "provider": provider,
            "fetched_at": "2025-06-13T18:00:00+08:00", "secid": symbol, "period": "daily", "adjust": 0,
            "requested_start": start, "requested_end": end, "data_version": market._data_version(frame),
        }
        market._write_cached(frame, directory / f"1_688061_{start}_{end}_fqt0.parquet")

    write(tmp_path, "eastmoney", "20250610", "20250611", {days[0]: 10.00, days[1]: 11.00})
    write(tmp_path / "baostock-research", "baostock", "20250611", "20250612", {days[1]: 11.02, days[2]: 12.00})
    quotes = research_quotes._read(symbol, days)
    assert [bar["date"] for bar in quotes["bars"]] == [days[0], days[2]]
    assert quotes["missing_dates"] == quotes["conflict_dates"] == [days[1]]
    parts = quotes["source"]["parts"]
    assert [(part["provenance"]["provider"], part["dates"]) for part in parts] == [
        ("eastmoney", days[:1]), ("baostock", days[2:]),
    ]
    assert parts[1]["provenance"]["fetched_at"] == "2025-06-13T18:00:00+08:00"
    assert quotes["bars"][-1]["reference_close"] == 10.0
    assert quotes["bars"][-1]["risk_warning"] is True


def test_market_agent_reads_only_selected_event_snapshot(monkeypatch):
    import pytest
    from agents.contract import AgentTask
    from agents.market_agent import MarketReportConclusion, run_market

    days = [f"2025-06-{day:02}" for day in range(1, 7)]
    series = {"bars": [{"date": day} for day in days], "metrics": {"return_5d": 0.02}}
    snapshot = {"information_cutoff_at": "2025-06-11T23:59:59+08:00", "publication_date": "2025-06-11",
                "captured_at": "2025-06-12T08:59:00+08:00",
                "last_eligible_session": days[-1], "stock_code": "688061", "stock": series, "benchmark": series}

    def read(event_id, run_key):
        assert (event_id, run_key) == ("e1", "news:r1")
        return snapshot

    monkeypatch.setattr(snapshots, "read_snapshot", read)
    task = AgentTask(task_id="t", as_of="2025-06-12T09:00:00+08:00",
                     params={"event_id": "e1", "news_run_id": "r1"})
    result = run_market(task)
    MarketReportConclusion.model_validate(result.conclusion)
    assert result.metrics == {"stock_return_5d": 0.02, "index_return_5d": 0.02}
    assert not result.predictions
    assert result.findings[0].structured_raw["time_window"] == "2025-06-01/2025-06-06"
    snapshot["captured_at"] = "2026-11-21T08:59:00+08:00"
    with pytest.raises(ValueError, match="没有已生成"):
        run_market(task)
    snapshot["captured_at"] = "2025-06-12T08:59:00+08:00"
    snapshot["last_eligible_session"] = "2025-06-11"
    with pytest.raises(ValueError, match="公告前截止点"):
        run_market(task)
