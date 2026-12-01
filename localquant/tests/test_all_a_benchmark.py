from contextlib import contextmanager
from copy import deepcopy
from datetime import date, timedelta
import json
import time

import pytest

from strategies.all_a_benchmark import freeze, replay
from strategies.all_a_evidence import BenchmarkRequest, EvidenceSet


def proof(session, hour="15:00:00"):
    return {"source_url": "https://fixture.test/research", "source_sha256": "a" * 64,
            "available_at": f"{session}T{hour}+08:00", "fetched_at": "2026-11-26T09:00:00+08:00"}


def trial():
    sessions = []
    day = date(2025, 1, 2)
    while len(sessions) < 104:
        if day.weekday() < 5:
            sessions.append(day.isoformat())
        day += timedelta(days=1)
    first, last = sessions[0], sessions[-1]
    markets = {"SSE": ["600001", "600002"], "SZSE": ["000001", "000002"], "BSE": ["920001", "920002"]}
    data = dict(scope="sample", calendars={}, securities={}, rosters={}, statuses={}, quotes={},
                openings={}, action_coverage={}, actions=[])
    for market, codes in markets.items():
        data["calendars"][market] = {"start": first, "end": last, "sessions": sessions, "evidence": proof(first)}
        keys = [f"{market}:{code}@2024-01-02" for code in codes]
        data["rosters"][market] = {day: {"securities": keys[:], "evidence": proof(day)} for day in sessions[60:]}
        for code, key in zip(codes, keys, strict=True):
            data["securities"][key] = {
                "exchange": market, "code": code, "list_date": "2024-01-02", "name": code,
                "board": "bse" if market == "BSE" else "main", "identity": proof("2024-01-02"),
            }
            data["statuses"][key] = {day: {"suspended": False, "risk_warning": False, "evidence": proof(day)}
                                     for day in sessions}
            change = 0.15 if code.endswith("2") else 0.04
            prices = {day: round(13 + idx * change, 2) for idx, day in enumerate(sessions)}
            data["quotes"][key] = {day: {
                "open": price, "high": price, "low": price, "close": price, "volume": 10000, "evidence": proof(day),
            } for day, price in prices.items()}
            data["openings"][key] = {day: {
                "status": "open", "open_price": prices[day], "reference_close": prices[sessions[index - 1]],
                "buy_limit": 0.1, "sell_limit": 0.1, "min_buy": 100, "step": 100, "max_quantity": 100_000,
                "evidence": proof(day, "09:30:00"), "rule": proof(first),
            } for index, day in enumerate(sessions) if index}
            data["action_coverage"][key] = {"start": first, "end": last, "evidence": proof(last)}
    return sessions, data


def run(sessions, data):
    scope = BenchmarkRequest(start=sessions[60], end=sessions[-1])
    return replay(freeze(scope, EvidenceSet.model_validate(data)))


def test_three_markets_dynamic_top_fraction_next_open_and_future_isolation():
    days, data = trial()
    result = run(days, data)
    assert result["status"] == "complete"
    assert result["evidence_scope"] == "sample"
    arm = result["momentum"]
    assert [line["date"] for line in arm["decisions"]] == [days[60], days[80], days[100]]
    assert [row["eligible_count"] for row in arm["decisions"]] == [6] * 3
    assert all(len(row["selected"]) == 2 for row in arm["decisions"])
    assert arm["orders"][0]["date"] == days[61]
    assert arm["orders"][0]["status"] == "simulated_fill"

    altered = deepcopy(data)
    key = "BSE:920002@2024-01-02"
    for day in days[80:]:
        altered["statuses"][key][day]["risk_warning"] = True
        for field in ("open", "high", "low", "close"):
            altered["quotes"][key][day][field] *= 1.05
    future = run(days, altered)["momentum"]
    assert arm["decisions"][0] == future["decisions"][0]
    for field in ("orders", "equity"):
        assert [row for row in arm[field] if row["date"] < days[80]] == [
            row for row in future[field] if row["date"] < days[80]]
    assert future["decisions"][1]["eligible_count"] == 5
    assert len(future["decisions"][1]["selected"]) == 1


def test_strict_inputs_block_missing_or_late_evidence():
    days, data = trial()
    data["rosters"]["BSE"][days[60]]["evidence"] = proof(days[60], "15:00:01")
    key = "SSE:600002@2024-01-02"
    data["quotes"][key][days[60]]["evidence"] = proof(days[60], "09:30:00")
    result = run(days, data)
    assert result["status"] == "data_blocked"
    assert {"check": "roster_unavailable", "market": "BSE", "date": days[60]} in result["issues"]
    assert {"check": "valuation_quote_unverified", "security": key, "date": days[60]} in result["issues"]
    data["scope"] = "full_market"
    result = run(days, data)
    assert [row["market"] for row in result["issues"] if row["check"] == "full_universe_coverage_unverified"] == [
        "SSE", "SZSE", "BSE"]


def test_next_open_suspension_and_unverified_order_keep_frozen_selection():
    days, data = trial()
    initial = run(days, data)["momentum"]["decisions"][0]
    first, second = initial["selected"]
    del data["openings"][first][days[61]]
    data["openings"][second][days[61]] = {"status": "suspended", "evidence": proof(days[61], "09:30:00")}
    result = run(days, data)
    assert result["status"] == "provisional"
    assert result["momentum"]["decisions"][0] == initial
    assert [row["reason"] for row in result["momentum"]["orders"] if row["date"] == days[61]] == [
        "opening_evidence_unverified", "suspended"]


def test_workbench_record_and_archive_replays_independently(tmp_path):
    from web.strategy_jobs import ResearchJobs, ResearchRequest, public_job

    days, data = trial()
    data["quotes"]["SSE:600002@2024-01-02"][days[60]]["evidence"] = proof(days[60], "15:03:00")
    jobs = ResearchJobs(tmp_path / "strategy_jobs", tmp_path / "unused.db")
    jobs.all_a_directory.mkdir()
    (jobs.all_a_directory / "three-markets.json").write_text(json.dumps(data), encoding="utf-8")
    request = ResearchRequest(comparison="all_a_momentum", start=days[60], end=days[-1],
                              all_a_dataset="three-markets", validation_mode="strict", all_a_decision_cutoff="15:05")
    assert jobs.all_a_coverage(request.model_copy(update={"all_a_decision_cutoff": "15:00"}))["status"] == "blocked"
    coverage = jobs.all_a_coverage(request)
    assert coverage["status"] == "ready"
    assert coverage["markets"]["BSE"]["timely_rosters"] == len(days[60:])
    assert coverage["markets"]["BSE"]["calendar_source"] == "https://fixture.test/research"
    try:
        job = jobs.create(request)
        for status in ("awaiting_approval", "completed"):
            if status == "completed":
                jobs.approve(job["id"], {"exclude_st": True})
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline and jobs.get(job["id"])["status"] not in (status, "failed"):
                time.sleep(0.01)
            state = jobs.get(job["id"])
            assert state["status"] == status, state.get("error")
            public = public_job(state)
            assert public["coverage"]["status"] == "ready"
            assert public["coverage"]["frozen"]["sha256"]
            assert [step["stage"] for step in public["stages"][:3]] == ["all_a_read", "all_a_check", "all_a_freeze"]
        assert jobs.report(job["id"])["all_a_momentum"]["status"] == "complete"
        assert state["request"]["all_a_decision_cutoff"] == "15:05"
        assert jobs.verify_archive(job["id"])["replay"]["status"] == "matched"
    finally:
        jobs.workers.shutdown()


def test_workbench_blocked_preview_keeps_counts_and_restart_keeps_inputs(tmp_path, monkeypatch):
    from web.strategy_jobs import ResearchJobs, ResearchRequest, public_job

    days, data = trial()
    del data["statuses"]["BSE:920002@2024-01-02"]
    jobs = ResearchJobs(tmp_path / "strategy_jobs", tmp_path / "unused.db")
    jobs.all_a_directory.mkdir()
    (jobs.all_a_directory / "trial.json").write_text(json.dumps(data), encoding="utf-8")
    request = ResearchRequest(comparison="all_a_momentum", start=days[60], end=days[-1], all_a_dataset="trial")
    try:
        preview = jobs.all_a_coverage(request)
        assert preview["status"] == "blocked"
        assert len(preview["issues"]) == 30
        assert preview["issue_counts"]["trading_status_unverified"] > 30
        monkeypatch.setattr(jobs.workers, "submit", lambda *_: None)
        job = jobs.create(request)
        jobs._prepare_all_a(job["id"], request)
        prepared = jobs.get(job["id"])
        assert public_job(prepared)["coverage"]["status"] == "blocked"
        input_path = jobs.root / job["id"] / "inputs.json"
        before = input_path.read_bytes()
        assert len(json.loads(before)["coverage"]["issues"]) > 30
        jobs.approve(job["id"], {"exclude_st": True})
        assert jobs.get(job["id"])["status"] == "queued"
    finally:
        jobs.workers.shutdown()
    restarted = ResearchJobs(jobs.root, jobs.db)
    try:
        assert restarted.get(job["id"])["status"] == "interrupted"
        assert input_path.read_bytes() == before
        clone = restarted.create(request.model_copy(update={"parent_id": job["id"]}))
    finally:
        restarted.workers.shutdown()
    assert restarted.get(clone["id"])["status"] == "awaiting_approval"
    assert json.loads((jobs.root / clone["id"] / "inputs.json").read_bytes()) == json.loads(before)


def test_local_gap_fill_continues_after_failure_and_uses_verified_suspension(tmp_path, monkeypatch):
    from quant import market
    from strategies import research_quotes

    dates = ["2025-06-23", "2025-06-24", "2025-06-25"]
    calls = []
    monkeypatch.setattr(market, "CACHE_DIR", tmp_path)

    def row(date_value, status="1"):
        return {"code": "sz.000001", "date": date_value, "tradestatus": status,
                "open": "10", "high": "10", "low": "10", "close": "10", "volume": "100"}

    research_quotes._download(lambda *_: [row(dates[1], "0")], "0.000001", [dates[1]])

    @contextmanager
    def fake_session():
        def fetch(code, first, last):
            calls.append((code, first.isoformat(), last.isoformat()))
            if first.isoformat() == dates[0]:
                raise RuntimeError("test unavailable")
            return [row(first.isoformat())]
        yield fetch

    monkeypatch.setattr(research_quotes, "daily_session", fake_session)
    result = research_quotes.prepare_quotes(["0.000001"], dates)["0.000001"]
    assert calls == [("sz.000001", dates[0], dates[0]), ("sz.000001", dates[2], dates[2])]
    assert result["confirmed_suspensions"] == [dates[1]]
    assert len(result["download_errors"]) == 1
    assert [bar["date"] for bar in result["bars"]] == [dates[2]]
    assert len(list((tmp_path / "baostock-research" / "responses").glob("*.json"))) == 2


def test_all_a_preparation_only_requests_confirmed_missing_sessions(tmp_path, monkeypatch):
    from strategies import all_a_import

    days, data = trial()
    key = "SZSE:000001@2024-01-02"
    missing = [days[59], days[60], days[61], days[62]]
    data["quote_requests"] = {key: {day: proof(day) for day in missing}}
    del data["quotes"][key][days[59]], data["quotes"][key][days[61]], data["quotes"][key][days[62]]
    data["statuses"][key][days[62]]["suspended"] = True
    calls = []

    def local(symbols, dates):
        symbol, = symbols
        calls.append((symbol, dates))
        return {symbol: {"source": None, "bars": [], "missing_dates": dates}}

    def remote(*args):
        raise AssertionError("read-only verification opened a provider session")

    monkeypatch.setattr(all_a_import, "read_cached_quotes", local)
    monkeypatch.setattr(all_a_import, "prepare_historical_quotes", remote)
    request = BenchmarkRequest(start=days[60], end=days[-1])
    all_a_import.complete_quotes(EvidenceSet.model_validate(data), request, tmp_path / "unused.db", download=False)
    assert calls == [("0.000001", [days[59]]), ("0.000001", [days[61]])]


def test_delisting_keeps_holdings_until_dated_settlement():
    days, data = trial()
    key = "BSE:920002@2024-01-02"
    delisted, settled = days[74], days[83]
    data["securities"][key].update(delist_date=delisted, retirement=proof(delisted))
    for day in days[74:]:
        data["rosters"]["BSE"][day]["securities"].remove(key)
    data["settlements"] = {key: {"cash_per_share": 2, "effective": days[80], "evidence": proof(settled)}}
    result = run(days, data)["momentum"]
    assert key in result["decisions"][0]["selected"]
    marks = {row["date"]: row for row in result["equity"]}
    quantity = marks[delisted]["positions"][key]
    assert quantity > 0 and key in marks[delisted]["unresolved_delistings"]
    assert marks[days[82]]["positions"][key] == quantity
    assert marks[settled]["positions"][key] == 0
    assert result["settlements"][0]["cash"] == 2 * quantity


def test_bse_quote_capture_rejects_wrong_identity(tmp_path, monkeypatch):
    from quant import market
    from strategies import bse_quotes

    day = "2025-06-23"
    calls = []
    monkeypatch.setattr(market, "CACHE_DIR", tmp_path)

    class Response:
        status_code = 200

        def json(self):
            code = "920002" if len(calls) == 1 else "920001"
            return {"data": {"code": code, "market": 0,
                              "klines": [f"{day},10,10,10,10,100,1000,0,0,0,1"]}}

    class Client:
        def get(self, url, *, params):
            calls.append(params)
            return Response()

    @contextmanager
    def session(**kwargs):
        yield Client()

    monkeypatch.setattr(bse_quotes, "PoliteClient", session)
    wrong = bse_quotes.bse_quotes("920001", [day], download=True)
    assert wrong["missing_dates"] == [day]
    assert "身份" in wrong["download_errors"][0]["reason"]
    correct = bse_quotes.bse_quotes("920001", [day], download=True)
    assert not correct["missing_dates"]
    assert correct["source"]["provenance"]["provider"] == "eastmoney"
    assert calls[1]["fqt"] == 0
    assert bse_quotes.bse_quotes("920001", [day], download=True)["bars"] == correct["bars"]
    assert len(calls) == 2


def test_project_calendar_loads_three_independently_checked_2025_series():
    from strategies.all_a_import import with_local_calendars

    _, data = trial()
    data["calendars"] = {}
    scope = BenchmarkRequest(start="2025-06-23", end="2025-06-30")
    evidence = with_local_calendars(EvidenceSet.model_validate(data), scope)
    assert set(evidence.calendars) == {"SSE", "SZSE", "BSE"}
    assert all(len(value.sessions) == 243 and value.observed_source for value in evidence.calendars.values())
    assert len({value.evidence.source_url for value in evidence.calendars.values()}) == 3


def test_walk_forward_registration_locks_inputs_and_holds_final_window_until_pass():
    from strategies.all_a_validation import AllAValidationPlan, register, validate

    days, data = trial()
    request = BenchmarkRequest(start=days[60], end=days[-1])
    tape = freeze(request, EvidenceSet.model_validate(data))

    def split(a, b, c, d):
        return {"train": {"start": days[a], "end": days[b]}, "validation": {"start": days[c], "end": days[d]}}

    plan = AllAValidationPlan(hypothesis="fixed 60-day benchmark", failure_condition="threshold not met",
                              min_excess=-1, max_drawdown=1,
                              folds=[split(60, 65, 66, 74), split(63, 76, 77, 87)], final=split(70, 90, 91, 103))
    receipt = register(tape, plan)
    result = validate(tape, receipt)
    assert result["status"] == "sealed" and result["evidence_scope"] == "sample"
    assert result["final"]["validation"]["start"] == days[91]
    assert validate(tape, receipt) == result
    harder = register(tape, plan.model_copy(update={"min_excess": 1}))
    assert validate(tape, harder)["final"] is None
    altered = deepcopy(receipt)
    altered["plan"]["min_excess"] = 0
    with pytest.raises(ValueError, match="登记不一致"):
        validate(tape, altered)


def test_whole_lot_budget_produces_diagnostic_when_no_orders_fill():
    days, data = trial()
    request = BenchmarkRequest(start=days[60], end=days[-1], initial_cash=1000)
    result = replay(freeze(request, EvidenceSet.model_validate(data)))
    assert result["status"] == "provisional"
    assert result["momentum"]["qualification_issues"] == ["no_simulated_fills"]
    assert "metrics" not in result["momentum"]


def test_dated_unbounded_rule_avoids_price_clipping_and_preserves_cash():
    days, data = trial()
    key = "BSE:920002@2024-01-02"
    day = days[61]
    normal = data["openings"][key][day]
    normal["open_price"] = normal["reference_close"] * 1.35
    data["quotes"][key][day]["open"] = normal["open_price"]
    data["quotes"][key][day]["high"] = normal["open_price"]
    bounded = run(days, data)["momentum"]
    order = next(row for row in bounded["orders"] if row["code"] == key and row["date"] == day)
    assert order["status"] == "blocked"
    normal.update(limit_mode="unbounded", buy_limit=None, sell_limit=None)
    unbounded = run(days, data)["momentum"]
    assert unbounded["decisions"][0] == bounded["decisions"][0]
    order = next(row for row in unbounded["orders"] if row["code"] == key and row["date"] == day)
    assert order["status"] == "simulated_fill" and order["limit_mode"] == "unbounded"
    assert order["price"] == pytest.approx(normal["open_price"] * 1.001)
    orders = [row for row in unbounded["orders"] if row["date"] == day and row["status"] == "simulated_fill"]
    mark = next(row for row in unbounded["equity"] if row["date"] == day)
    assert mark["cash"] == pytest.approx(100000 - sum(row["quantity"] * row["price"] + row["fees"] for row in orders))
    assert mark["cash"] >= 0


def test_conversion_moves_only_verified_shares_at_dated_close():
    days, data = trial()
    origin, target = "BSE:920002@2024-01-02", "SZSE:000001@2024-01-02"
    delisted, delivered = days[74], days[83]
    data["securities"][origin].update(delist_date=delisted, retirement=proof(delisted))
    for session in days[74:]:
        data["rosters"]["BSE"][session]["securities"].remove(origin)
    data["conversions"] = {origin: {"effective": days[80], "target_security": target,
                                    "shares_per_share": "2", "evidence": proof(delivered)}}
    arm = run(days, data)["momentum"]
    marks = {row["date"]: row for row in arm["equity"]}
    shares = marks[days[82]]["positions"][origin]
    assert shares > 0 and origin in marks[days[82]]["unresolved_delistings"]
    assert marks[delivered]["positions"][origin] == 0
    assert marks[delivered]["positions"][target] == marks[days[82]]["positions"].get(target, 0) + 2 * shares
    assert marks[delivered]["cash"] == marks[days[82]]["cash"]
    assert arm["settlements"][0]["target_shares"] == 2 * shares

    data["conversions"][origin]["shares_per_share"] = "0.000001"
    result = run(days, data)
    assert result["status"] == "provisional"
    assert result["momentum"]["conversion_issues"][0]["check"] == "conversion_fraction_unverified"
    assert not result["momentum"]["settlements"]


def test_registered_close_cutoff_admits_only_same_session_available_data():
    days, data = trial()
    signal_day = days[60]
    key = "BSE:920002@2024-01-02"
    data["quotes"][key][signal_day]["evidence"] = proof(signal_day, "15:03:00")
    data["statuses"][key][signal_day]["evidence"] = proof(signal_day, "15:02:00")
    data["rosters"]["BSE"][signal_day]["evidence"] = proof(signal_day, "15:04:00")
    assert run(days, data)["status"] == "data_blocked"
    scope = BenchmarkRequest(start=signal_day, end=days[-1], decision_cutoff="15:05")
    tape = freeze(scope, EvidenceSet.model_validate(data))
    result = replay(tape)
    assert result["status"] == "complete"
    assert result["parameters"]["decision_cutoff"] == "15:05"
    assert result["momentum"]["decisions"][0]["execution_date"] == days[61]
    data["quotes"][key][signal_day]["evidence"] = proof(signal_day, "15:05:01")
    assert replay(freeze(scope, EvidenceSet.model_validate(data)))["status"] == "data_blocked"
    data["quotes"][key][signal_day]["evidence"] = proof(signal_day, "14:59:59")
    assert replay(freeze(scope, EvidenceSet.model_validate(data)))["status"] == "data_blocked"
