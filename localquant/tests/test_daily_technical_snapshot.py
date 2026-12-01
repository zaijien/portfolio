from copy import deepcopy
from datetime import date, timedelta
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
from threading import Thread
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest

from quant import daily_snapshot
from scripts.daily_technical_snapshot import main
from web.server import Handler


@pytest.fixture
def quotes(monkeypatch):
    first = date(2025, 3, 24)
    days = [(first + timedelta(days=i)).isoformat() for i in range(98) if i % 7 < 5]
    source = SimpleNamespace(verified=True, reason=None, version="calendar", calendar=SimpleNamespace(dates=days),
                             coverage=SimpleNamespace(verified_version=lambda *args: "verified-span"))
    monkeypatch.setattr(daily_snapshot, "load_calendar_source", lambda market: source)
    data = {}
    for secid, step in (("1.600048", 1), ("1.000001", 0)):
        prices = [100 + step * i for i in range(len(days))]
        data[secid] = {day: {"date": day, "open": price, "close": price, "low": price, "high": price,
                             "volume": 200 if i >= 65 else 100}
                       for i, (day, price) in enumerate(zip(days, prices))}

    def read(secid, wanted):
        return {"bars": [deepcopy(data[secid][day]) for day in wanted if day in data[secid]],
                "source": {"cache_file": secid, "cache_sha256": "1" * 64}}

    monkeypatch.setattr(daily_snapshot, "_read_bars", read)
    return days, data


def test_indicators_and_exact_close_boundary(quotes):
    days, data = quotes
    kwargs = {"stock_code": "600048", "start": days[0]}
    before = daily_snapshot.capture(**kwargs, as_of=f"{days[-1]}T14:59:59+08:00")
    after = daily_snapshot.capture(**kwargs, as_of=f"{days[-1]}T15:00:00+08:00")
    assert before["sessions"] == days[:-1]
    assert after["sessions"] == days
    assert after["historical_availability_verified"] is False
    metrics = after["result"]["series"]["stock"]["metrics"]
    assert metrics["sma"] == {"5": 167, "20": 159.5, "60": 139.5}
    assert metrics["rsi_14"] == 100
    assert metrics["macd_12_26_9"] == {"line": 7, "signal": 7, "histogram": 0}
    assert metrics["volume_5_vs_prior_15"] == 2
    assert after["result"]["series"]["benchmark"]["metrics"]["rsi_14"] == 50
    assert after["result"]["stock_minus_benchmark_return"]["5"] == pytest.approx(169 / 164 - 1)
    data["1.600048"][days[-1]]["close"] = 1_000_000
    assert daily_snapshot.capture(**kwargs, as_of=before["as_of"]) == before


def test_partial_data_does_not_bridge_gaps_or_use_zero_volume(quotes):
    days, data = quotes
    del data["1.600048"][days[-3]]
    data["1.600048"][days[-2]]["volume"] = 0
    snapshot = daily_snapshot.capture("600048", days[0], f"{days[-1]}T15:00:00+08:00")
    stock = snapshot["result"]["series"]["stock"]
    assert stock["status"] == "partial"
    assert stock["missing_dates"] == [days[-3]]
    assert stock["zero_volume_dates"] == [days[-2]]
    assert stock["trailing_usable_sessions"] == 1
    assert stock["metrics"]["sma"]["5"] is None
    assert snapshot["result"]["stock_minus_benchmark_return"]["5"] is None


def test_saved_snapshot_recomputes_without_cache(quotes, monkeypatch, tmp_path, capsys):
    days, _ = quotes
    path = tmp_path / "snapshot.json"
    assert main(["capture", "--stock", "600048", "--start", days[0], "--as-of",
                 f"{days[-1]}T15:00:00+08:00", "--output", str(path)]) == 0
    monkeypatch.setattr(daily_snapshot, "_read_bars", lambda *args: pytest.fail("verify should not read live data"))
    assert main(["verify", "--snapshot", str(path)]) == 0
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["status"] == "matched"
    bad = json.loads(path.read_bytes())
    bad["result"]["series"]["stock"]["metrics"]["sma"]["5"] = 999
    body = {key: value for key, value in bad.items() if key != "sha256"}
    bad["sha256"] = daily_snapshot._hash(body)
    with pytest.raises(ValueError, match="复算"):
        daily_snapshot.verify(bad)


def test_workbench_route_validates_local_origin_and_query(quotes):
    days, _ = quotes
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    route = "/api/market/daily-technical"
    query = urlencode({"stock": "600048", "start": days[0], "as_of": f"{days[-1]}T15:00:00+08:00"})

    def call(path, headers=None):
        conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        try:
            conn.request("GET", path, headers=headers or {})
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    try:
        status, result = call(f"{route}?{query}")
        assert status == 200 and daily_snapshot.verify(result) is None
        assert call(f"{route}?{query}", {"Sec-Fetch-Site": "cross-site"})[0] == 403
        assert call(f"{route}?{query}&stock=600048")[0] == 422
        assert call(f"{route}?{query.replace('600048', '000001')}")[0] == 422
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
