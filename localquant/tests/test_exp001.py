from copy import deepcopy
from datetime import date, timedelta
import json

from scripts.run_exp001 import main
from strategies.all_a_evidence import EvidenceSet
from strategies.exp001 import MATRIX, MarketBenchmark, Plan, _recovery, freeze, replay
from test_all_a_benchmark import proof


def sample():
    monday = date(2024, 1, 8)
    days = [(monday + timedelta(days=index)).isoformat() for index in range(308) if index % 7 < 5]
    evidence = {key: {} for key in ("calendars", "securities", "rosters", "statuses", "quotes", "openings", "action_coverage")}
    evidence.update(scope="sample", actions=[])
    exchanges = {"SSE": "600", "SZSE": "000", "BSE": "920"}
    for market, prefix in exchanges.items():
        calendar = {"start": days[0], "end": days[-1], "sessions": days, "evidence": proof(days[0])}
        evidence["calendars"][market] = calendar
        members = []
        for offset in range(15):
            code = f"{prefix}{offset:03}"
            key = f"{market}:{code}@2023-01-03"
            members.append(key)
            evidence["securities"][key] = {"exchange": market, "code": code, "name": code, "list_date": "2023-01-03",
                                           "board": "bse" if market == "BSE" else "main", "identity": proof(days[0])}
            evidence["statuses"][key] = {day: {"suspended": False, "risk_warning": False, "evidence": proof(day)}
                                         for day in days}
            quotes = {}
            for index, day in enumerate(days):
                price = 10 + index * (offset + 1) * .001
                quotes[day] = {"open": price, "high": price, "low": price, "close": price, "volume": 100000,
                               "evidence": proof(day)}
            evidence["quotes"][key] = quotes
            evidence["openings"][key] = {day: {"status": "open", "open_price": quotes[day]["open"],
                "reference_close": quotes[days[index - 1]]["close"], "min_buy": 100, "step": 100,
                "buy_limit": .10, "sell_limit": .10, "max_quantity": 100000, "evidence": proof(day, "09:30:00"),
                "rule": proof(days[0])} for index, day in enumerate(days) if index}
            evidence["action_coverage"][key] = {"start": days[0], "end": days[-1], "evidence": proof(days[-1])}
        evidence["rosters"][market] = {day: {"securities": members, "evidence": proof(day)} for day in days[120:]}
    plan = Plan.model_validate({"start": days[120], "end": days[-1], "initial_cash": 300000, "exclude_st": True,
        "decision_cutoff": "15:00", "universe_name": "合成股票池", "benchmark_id": "fixture-index",
        "benchmark_basis": "price", "benchmark_source": proof(days[0]), "reserved_from": "2025-01-06",
        "evidence_scope": "sample", "min_fill_rate": .01})
    indexed = {day: quote for day, quote in next(iter(evidence["quotes"].values())).items() if day >= plan.start}
    benchmark = MarketBenchmark(index_id=plan.benchmark_id, basis="price", bars=indexed)
    return days, plan, evidence, benchmark


def test_matrix_executes_with_common_warmup_and_next_open():
    days, plan, evidence, index = sample()
    report = replay(freeze(plan, EvidenceSet.model_validate(evidence), index))
    assert report["status"] == "complete", report["issues"]
    for name, (lookback, top, interval) in MATRIX.items():
        arm = report["arms"][name]
        first = arm["decisions"][0]
        assert first["lookback_date"] == days[120 - lookback]
        assert len(first["selected"]) == top
        assert [row["date"] for row in arm["decisions"]] == days[120:-1:interval]
        assert arm["orders"][0]["date"] == days[121]
        performance = report["portfolio_report"]["arms"][name]["performance"]
        assert performance["es_95"] is not None and performance["daily_std"] is not None
        assert all(row["cash"] >= -1e-7 for row in arm["equity"])


def test_preflight_missing_openings_and_future_quote_invariance():
    days, plan, evidence, index = sample()
    baseline = replay(freeze(plan, EvidenceSet.model_validate(evidence), index))
    changed = deepcopy(evidence)
    key = next(iter(changed["quotes"]))
    day = days[145]
    for field in ("open", "high", "low", "close"):
        changed["quotes"][key][day][field] *= 1.1
    future = replay(freeze(plan, EvidenceSet.model_validate(changed), index))
    for name in MATRIX:
        for section in ("equity", "decisions", "orders"):
            assert [row for row in baseline["arms"][name][section] if row["date"] < day] == [
                row for row in future["arms"][name][section] if row["date"] < day]
    del changed["openings"][key][days[121]]
    blocked = replay(freeze(plan, EvidenceSet.model_validate(changed), index))
    assert blocked["status"] == "data_blocked" and "arms" not in blocked
    assert {"check": "opening_or_rule_unverified", "security": key, "date": days[121]} in blocked["issues"]


def test_recovery_and_check_entry(tmp_path, capsys):
    path = tmp_path / "tape.json"
    days, plan, evidence, benchmark = sample()
    path.write_text(json.dumps(freeze(plan, EvidenceSet.model_validate(evidence), benchmark)), encoding="utf-8")
    assert main(["check", "--tape", str(path)]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "ready"
    equity = [{"date": day, "value": value} for day, value in zip(days, [110, 90, 100, 110])]
    assert _recovery(equity, 100)["sessions"] == 2
    assert _recovery(equity[:-1], 100)["status"] == "unrecovered"
