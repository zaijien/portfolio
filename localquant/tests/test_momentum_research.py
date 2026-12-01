from datetime import date, timedelta
from contextlib import closing
from copy import deepcopy
from time import monotonic, sleep
import json

import pytest

from scripts.run_momentum_experiment import main
from strategies.action_ledger import Portfolio, fingerprint, read_action_evidence, total_return_index
from strategies.corporate_actions import Disclosure
from strategies.momentum_experiment import MomentumScope, compare_momentum, freeze_tape
from strategies.momentum_validation import ValidationPlan, register, review_sealed, validate_momentum, verify_validation
from strategies.research_execution import OpeningOrders, rule_on
from strategies.weekly_research import Bar, ReplayData
from store.db import apply_migrations, connect
from strategies.historical_pool import freeze_pool
from strategies.security_history import identity_record, roster_record, save_evidence
from strategies.research_data import restore_inputs
from strategies.retirement import RetirementLedger, parse_events


def action_with_dates(record, ex, delivery, pay):
    return Disclosure(code="600001", announced_date=date.fromisoformat(record) - timedelta(days=2),
                      record_date=record, ex_date=ex, share_effective_date=delivery, pay_date=pay,
                      cash_per_share_gross="0.5", shares_added_per_share="0.2",
                      source_url="https://www.sse.com.cn/example.pdf")


def test_entitlement_uses_record_day_and_survives_sale_until_delivery():
    action = action_with_dates("2025-06-13", "2025-06-16", "2025-06-17", "2025-06-19")
    account = Portfolio(100, {"600001": 100})
    account.close_session("2025-06-13", [action])
    assert account.marks({"600001": 10})["value"] == 1100
    account.open_session("2025-06-16")
    mark = account.marks({"600001": 8})
    assert (mark["cash"], mark["cash_receivable"], mark["pending_share_value"], mark["value"]) == (100, 50, 160, 1110)
    assert mark["deployable_value"] == 900
    assert account.pending_shares("600001") == 20
    fill = OpeningOrders("2025-06-16").execute(
        account, "600001", "sell", 100, "2025-06-13", {"2025-06-16": Bar(8, 8, 8, False)}, ex_date=True,
    )
    assert fill["status"] == "simulated_fill"
    cash_after_sale = account.cash
    account.open_session("2025-06-17")
    assert account.positions["600001"] == 20
    account.open_session("2025-06-19")
    assert account.cash == cash_after_sale
    account.close_session("2025-06-19", [action])
    account.close_session("2025-06-19", [])
    assert account.cash == cash_after_sale + 50

    prices = {"2025-06-13": Bar(10, 10), "2025-06-16": Bar(8, 8)}
    assert total_return_index(list(prices), prices, [action])["2025-06-16"] == pytest.approx(1.01)


def test_new_execution_gate_rules_sellability_reference_and_suspension():
    first = "2025-06-16"
    next_day = "2025-06-17"
    account = Portfolio(20_000)
    market = {first: Bar(10, 10, 10, False), next_day: Bar(10, 10, 10, False)}
    executor = OpeningOrders(first)
    assert executor.execute(account, "688169", "buy", 199, None, market)["reason"] == "below_minimum_order"
    assert executor.execute(account, "688169", "buy", 201, None, market)["quantity"] == 201
    assert executor.execute(account, "688169", "sell", 201, None, market)["reason"] == "insufficient_sellable_t_plus_one"
    assert OpeningOrders(next_day).execute(account, "688169", "sell", 201, first, market)["status"] == "simulated_fill"
    assert rule_on("600001", first).min_quantity == 100
    assert rule_on("600001", "2026-07-06").source_url != rule_on("600001", "2026-07-03").source_url
    old_st = OpeningOrders("2026-07-03").execute(
        account, "600001", "buy", 100, None, {"2026-07-03": Bar(10.5, 10.5, 10, True)},
    )
    new_st = OpeningOrders("2026-07-06").execute(
        account, "600001", "buy", 100, None, {"2026-07-06": Bar(10.5, 10.5, 10, True)},
    )
    assert old_st["reason"] == "limit_up" and new_st["status"] == "simulated_fill"
    assert executor.execute(account, "688169", "buy", 200, None, {}, suspended=True)["reason"] == "confirmed_suspension"
    price = {"2025-06-13": Bar(10, 10), first: Bar(8, 8)}
    assert executor.execute(account, "600001", "buy", 100, "2025-06-13", price,
                            ex_date=True)["reason"] == "missing_reference_close"


@pytest.mark.parametrize(("available_at", "precision", "issue"), [
    ("2025-06-16T12:00:00+08:00", "day", "action_available_after_record_cutoff"),
    ("2025-06-13T15:00:01+08:00", "minute", "action_available_after_record_cutoff"),
    (None, "minute", "action_availability_unverified"),
    ("2025-06-13T15:00:00", "minute", "action_availability_unverified"),
    ("2025-06-13T15:00:00+08:00", "minute", None),
    (None, "day", None),
])
def test_company_actions_enforce_historical_record_cutoff(available_at, precision, issue):
    action = action_with_dates("2025-06-13", "2025-06-16", "2025-06-17", "2025-06-19")
    row = {**action.model_dump(mode="json"), "historical_available_at": available_at,
           "announcement_precision": precision}
    bundle = {"schema_version": 1, "start": "2025-06-01", "end": "2025-06-30",
              "stocks": {"600001": {"status": "events_found", "coverage_complete": True, "verified_events": [row]}}}
    ready, issues = read_action_evidence({**bundle, "sha256": fingerprint(bundle)}, ["600001"],
                                         "2025-06-01", "2025-06-30")
    assert [entry["check"] for entry in issues] == ([issue] if issue else [])
    assert ready == ([] if issue else [action])


def sample():
    base = date(2025, 1, 6)
    days = [(base + timedelta(days=i)).isoformat() for i in range(365) if i % 7 < 5]
    act = action_with_dates(days[149], days[150], days[151], days[153])
    stocks = {"600001": {}, "688169": {}}
    index = {}
    for idx, session in enumerate(days):
        rising = 10 + idx * 0.035
        price = rising if idx < 150 else (rising - 0.5) / 1.2
        stocks["600001"][session] = Bar(price, price, price if idx == 150 else None, False)
        slow = 17 + idx * 0.01
        stocks["688169"][session] = Bar(slow, slow)
        market_price = 100 + idx * 0.08 + (idx % 4) * 0.01
        index[session] = Bar(market_price, market_price)
    tape = freeze_tape(ReplayData(days, stocks, index, [], []), {}, "fixture", fixture_actions=[act])
    scope = MomentumScope(stocks=list(stocks), start=days[120], end=days[250], initial_cash=100_000)

    def fold(train_end, val_start, val_end):
        return {"train": {"start": days[120], "end": days[train_end]},
                "validation": {"start": days[val_start], "end": days[val_end]}}

    plan = ValidationPlan(scope=scope, hypothesis="动量夹具", failure_condition="低于事先登记的阈值",
                          min_excess=-0.5, max_drawdown=0.5, min_decision_coverage=1, min_fill_rate=0.05,
                          folds=[fold(145, 146, 173), fold(177, 178, 207)], final=fold(210, 211, 245))
    return tape, scope, plan


def test_common_tape_and_benchmark_include_corporate_actions():
    tape, scope, _ = sample()
    compare = compare_momentum(tape, scope)
    assert compare["status"] == "complete"
    assert compare["provenance"] == "fixture"
    assert list(compare["arms"]) == ["20", "60", "120"]
    assert all(row["status"] == "complete" for row in compare["arms"].values())
    assert {row["date"] for row in compare["arms"]["20"]["decisions"]} == {
        row["date"] for row in compare["arms"]["120"]["decisions"]
    }
    assert any(row["type"] == "cash_delivery" for row in compare["benchmark"]["corporate_actions"])
    assert any(row["type"] == "share_delivery" for row in compare["arms"]["20"]["corporate_actions"])


def test_delayed_claims_do_not_inflate_preopen_target_budget():
    tape, scope, _ = sample()
    scope = scope.model_copy(update={"tax_policy": "gross"})
    data = restore_inputs(tape["data"])
    record = Disclosure.model_validate(tape["fixture_actions"][0])
    delayed = record.model_copy(update={"pay_date": date.fromisoformat(data.days[160]),
                                        "share_effective_date": date.fromisoformat(data.days[160])})
    higher = delayed.model_copy(update={"cash_per_share_gross": delayed.cash_per_share_gross * 3})
    results = [compare_momentum(freeze_tape(data, {}, "fixture", fixture_actions=[item]), scope, (20,))["arms"]["20"]
               for item in (delayed, higher)]
    decision_day = data.days[154]
    decisions = [next(row for row in result["decisions"] if row["date"] == decision_day) for result in results]
    marks = [next(row for row in result["equity"] if row["date"] == decision_day) for result in results]
    assert marks[0]["cash_receivable"] > 0
    assert marks[1]["value"] > marks[0]["value"]
    assert decisions[0]["sizing_budget"] == decisions[1]["sizing_budget"]
    assert decisions[0]["targets"] == decisions[1]["targets"]


def test_uncovered_rule_after_first_session_blocks_experiment(monkeypatch):
    from strategies import momentum_experiment
    tape, scope, _ = sample()
    data = restore_inputs(tape["data"])
    blocked_day = data.days[150]
    original = momentum_experiment.rule_on
    monkeypatch.setattr(momentum_experiment, "rule_on",
        lambda code, session: None if code == "600001" and session == blocked_day else original(code, session))
    outcome = compare_momentum(tape, scope)
    assert outcome["status"] == "data_blocked"
    assert any(row["check"] == "rules_uncovered" and blocked_day in row["dates"] for row in outcome["issues"])


def test_frozen_source_hashes_are_enforced_even_if_tape_digest_is_recomputed(tmp_path):
    from strategies.replay_versions import verify_engine_sources
    tape, scope, plan = sample()
    tape["engine_sources"]["strategies/action_ledger.py"] = "0" * 64
    tape["sha256"] = fingerprint({key: value for key, value in tape.items() if key != "sha256"})
    with pytest.raises(ValueError, match="引擎源代码指纹"):
        compare_momentum(tape, scope)
    with pytest.raises(ValueError, match="登记源代码指纹"):
        register(plan, tape)
    file = tmp_path / "strategies" / "action_ledger.py"
    file.parent.mkdir()
    file.write_text("corresponding version", encoding="utf-8")
    with pytest.raises(ValueError, match="原始提交与登记"):
        verify_engine_sources(tmp_path, {"strategies/action_ledger.py": "0" * 64})


def test_historical_pool_remembers_future_delisted_security_and_rebuilds_benchmark(tmp_path, monkeypatch):
    tape, scope, plan = sample()
    data = restore_inputs(tape["data"])
    captured = "2026-11-25T12:00:00+08:00"
    removal = data.days[190]
    with closing(connect(tmp_path / "pool.db")) as db:
        apply_migrations(db)
        for code in scope.stocks:
            row = {"code": "sh." + code, "ipoDate": "2001-01-01", "type": "1",
                   "outDate": removal if code == "600001" else ""}
            save_evidence(db, identity_record(row["code"], [row], captured))
        for session in data.days:
            rows = [{"code": "sh." + code, "tradeStatus": "1"} for code in scope.stocks
                    if code != "600001" or session < removal]
            save_evidence(db, roster_record(session, rows, captured))
        pool = freeze_pool(db, data.days, scope.stocks)
    dynamic = freeze_tape(data, {}, "fixture", fixture_actions=[Disclosure.model_validate(row)
                          for row in tape["fixture_actions"]], pool_bundle=pool)
    outcome = compare_momentum(dynamic, scope, (20,))
    assert outcome["status"] == "complete"
    assert outcome["benchmark_policy"] == "weekly_dynamic_equal_weight"
    assert "benchmark_buy_hold" in outcome
    assert "600001" in outcome["historical_pool"][removal]["eligible"]
    assert "600001" not in outcome["historical_pool"][data.days[191]]["eligible"]
    assert any("600001" in row.get("selected", []) for row in outcome["arms"]["20"]["decisions"]
               if row["date"] < removal)
    assert all("600001" not in row.get("selected", []) for row in outcome["arms"]["20"]["decisions"]
               if row["date"] > removal)
    future_pool = deepcopy(pool)
    future_day = data.days[220]
    altered = future_pool["records"][future_day]["record"]
    altered["rows"] = [{"code": "sh.600001", "tradeStatus": "1"}]
    future_pool["records"][future_day]["sha256"] = fingerprint(altered)
    future_pool["sha256"] = fingerprint({k: v for k, v in future_pool.items() if k != "sha256"})
    changed_tape = freeze_tape(data, {}, "fixture", fixture_actions=[Disclosure.model_validate(row)
                             for row in tape["fixture_actions"]], pool_bundle=future_pool)
    altered_outcome = compare_momentum(changed_tape, scope, (20,))
    early = lambda report: [row for row in report["arms"]["20"]["decisions"] if row["date"] <= future_day]
    assert early(altered_outcome) == early(outcome)
    for section in ("orders", "equity"):
        prefix = lambda report: [row for row in report["arms"]["20"][section] if row["date"] <= future_day]
        assert prefix(altered_outcome) == prefix(outcome)
    later_prices = deepcopy(data.stocks)
    changed_day = data.days[221]
    prior_bar = later_prices["688169"][changed_day]
    later_prices["688169"][changed_day] = Bar(prior_bar.open * 1.04, prior_bar.close * 1.04,
                                                prior_bar.reference_close, prior_bar.risk_warning)
    price_tape = freeze_tape(ReplayData(data.days, later_prices, data.index, [], []), {}, "fixture",
        fixture_actions=[Disclosure.model_validate(row) for row in tape["fixture_actions"]], pool_bundle=pool)
    price_outcome = compare_momentum(price_tape, scope, (20,))
    for section in ("decisions", "orders", "equity"):
        prefix = lambda report: [row for row in report["arms"]["20"][section] if row["date"] <= future_day]
        assert prefix(price_outcome) == prefix(outcome)
    retired_data = ReplayData(data.days, {**data.stocks,
        "600001": {day: bar for day, bar in data.stocks["600001"].items() if day < removal}},
        data.index, [], [])
    retired = freeze_tape(retired_data, {}, "fixture", fixture_actions=[Disclosure.model_validate(row)
        for row in tape["fixture_actions"]], pool_bundle=pool,
        lifecycle=[retired_event("delisted", removal)])
    retired_report = compare_momentum(retired, scope, (20,))
    final = retired_report["arms"]["20"]
    assert final["unresolved_exit"] and final["status"] == "provisional"
    assert final["equity"][-1]["positions"]["600001"] > 0
    assert final["equity"][-1]["unsettled_position_value"] > 0
    assert final["metrics"]["net_return_excluding_unsettled"] < final["metrics"]["net_return_including_unsettled"]
    assert final["metrics"]["excess_vs_pool"] is None
    assert final["retirement_records"] == []
    risk = final["metrics"]["risk_by_valuation"]
    assert risk["excluding_unsettled"]["max_drawdown"] > risk["including_unsettled"]["max_drawdown"]
    assert final["metrics"]["max_drawdown"] == risk["excluding_unsettled"]["max_drawdown"]
    assert risk["including_unsettled"]["daily_returns"] != risk["excluding_unsettled"]["daily_returns"]
    converted_tape = freeze_tape(retired_data, {}, "fixture", fixture_actions=[Disclosure.model_validate(row)
        for row in tape["fixture_actions"]], pool_bundle=pool,
        lifecycle=[retired_event("delisted", removal),
                   retired_event("security_conversion", data.days[191], converted_code="400001", conversion_ratio=1)])
    converted = compare_momentum(converted_tape, scope, (20,))["arms"]["20"]
    end = converted["equity"][-1]
    assert end["unsettled_conversion_valuation"] == "unknown"
    assert end["unsettled_conversion_value_included"] == 0
    assert end["value"] == end["value_excluding_unsettled"]
    assert converted["unresolved_exit"]
    assert verify_validation(dynamic, validate_momentum(dynamic, register(plan, dynamic)))["status"] == "matched"
    from web import strategy_jobs
    monkeypatch.setattr(strategy_jobs, "load_research_data", lambda *args, **kwargs: (data, {}))
    jobs = strategy_jobs.ResearchJobs(tmp_path / "jobs", tmp_path / "not-used.db", adapter_factory=lambda: None)
    monkeypatch.setattr(jobs, "_historical_tape", lambda request, data, coverage, job_id: freeze_tape(
        data, coverage, "fixture", fixture_actions=[Disclosure.model_validate(row)
        for row in tape["fixture_actions"]], pool_bundle=pool))
    try:
        for mode in ("strict", "exploratory"):
            request = strategy_jobs.ResearchRequest(stocks=scope.stocks, start=scope.start, end=scope.end,
                comparison="historical_momentum", initial_cash=scope.initial_cash, validation_mode=mode)
            job_id = jobs.create(request)["id"]
            limit = monotonic() + 10
            while jobs.get(job_id)["status"] == "preparing" and monotonic() < limit:
                sleep(0.02)
            assert jobs.get(job_id)["status"] == "awaiting_approval", jobs.get(job_id)
            jobs.approve(job_id, strategy_jobs.HistoricalRules())
            while jobs.get(job_id)["status"] in ("queued", "running") and monotonic() < limit:
                sleep(0.02)
            assert jobs.get(job_id)["status"] == "completed", jobs.get(job_id)
            report = jobs.report(job_id)
            assert report["historical_momentum"]["status"] == ("data_blocked" if mode == "strict" else "complete")
            assert jobs.verify_archive(job_id)["replay"]["status"] == "matched"
            from scripts.verify_strategy_archive import main as verify_archive_cli
            assert verify_archive_cli([str(jobs.root / job_id), "--replay"]) == 0
    finally:
        jobs.workers.shutdown(wait=True)


def retired_event(kind, day, **fields):
    return {"code": "600001", "kind": kind, "effective_date": day,
            "available_at": day + "T08:00:00+08:00", "source_url": "https://www.sse.com.cn/example",
            "evidence_id": kind + "-" + day, **fields}


def test_retirement_cash_requires_explicit_settlement_and_no_retroactive_cash():
    rows = [retired_event("delisted", "2025-06-10"),
            retired_event("cash_settlement", "2025-06-12", cash_per_share=0.26)]
    rows[1]["available_at"] = "2025-06-13T16:00:00+08:00"
    ledger = RetirementLedger(parse_events(rows, ["600001"]))
    portfolio = Portfolio(1000, {"600001": 200})
    assert ledger.order_rule("600001", "2025-06-10", "sell")[0] == "security_delisted"
    for day in ("2025-06-10", "2025-06-12", "2025-06-13"):
        ledger.close_session(day, portfolio)
        assert portfolio.cash == 1000 and portfolio.positions["600001"] == 200
    assert ledger.unresolved("2025-06-13", portfolio.positions) == ["600001"]
    ledger.close_session("2025-06-16", portfolio)
    ledger.close_session("2025-06-17", portfolio)
    assert portfolio.cash == 1052 and portfolio.positions["600001"] == 0
    assert len(ledger.records) == 1


def test_retirement_sale_only_when_session_rule_and_price_allow():
    rows = [retired_event("delisting_started", "2025-06-10"),
            retired_event("sale_rule", "2025-06-11", sale_limit=0.1)]
    ledger = RetirementLedger(parse_events(rows, ["600001"]))
    portfolio = Portfolio(1000, {"600001": 200})
    bars = {"2025-06-10": Bar(10, 10, 10, False), "2025-06-11": Bar(9, 9, 10, False)}
    blocked = OpeningOrders("2025-06-10").execute(portfolio, "600001", "sell", 200, None, bars, retirement=ledger)
    assert blocked["reason"] == "delisting_sale_rule_unverified"
    blocked = OpeningOrders("2025-06-11").execute(portfolio, "600001", "sell", 200, "2025-06-10", bars, retirement=ledger)
    assert blocked["status"] == "blocked" and portfolio.positions["600001"] == 200
    bars["2025-06-11"] = Bar(9.8, 9.8, 10, False)
    fill = OpeningOrders("2025-06-11").execute(portfolio, "600001", "sell", 200, "2025-06-10", bars, retirement=ledger)
    assert fill["status"] == "simulated_fill" and portfolio.positions["600001"] == 0


def test_next_open_and_close_cannot_change_preopen_share_requests():
    tape, scope, _ = sample()
    result = compare_momentum(tape, scope, (20,))
    expected = result["arms"]["20"]
    case = next(row for row in expected["orders"] if row["status"] == "simulated_fill")
    benchmark = result["benchmark"]["orders"][0]
    changed = deepcopy(tape)
    changed.pop("sha256")
    for order in (case, benchmark):
        bar = changed["data"]["stocks"][order["code"]][order["date"]]
        bar["open"] *= 1.04
        bar["close"] *= 1.07
    # Run the benchmark and strategy independently so the benchmark-day close is not part of the second test.
    strategy_tape = deepcopy(tape)
    strategy_tape.pop("sha256")
    strategy_tape["data"]["stocks"][case["code"]][case["date"]] = changed["data"]["stocks"][case["code"]][case["date"]]
    outcome = compare_momentum({**strategy_tape, "sha256": fingerprint(strategy_tape)}, scope, (20,))["arms"]["20"]
    actual = next(row for row in outcome["orders"] if (row["date"], row["code"]) == (case["date"], case["code"]))
    assert actual["requested"] == case["requested"] and actual["sizing_price"] == case["sizing_price"]
    assert actual["price"] != case["price"]
    actual_benchmark = compare_momentum({**changed, "sha256": fingerprint(changed)}, scope, (20,))["benchmark"]["orders"][0]
    assert actual_benchmark["requested"] == benchmark["requested"]
    assert actual_benchmark["price"] != benchmark["price"]


def test_rolling_final_lock_immutability_and_offline_replay(tmp_path):
    tape, _, plan = sample()
    tape_path, plan_path, plan_receipt = (tmp_path / name for name in ("tape.json", "plan.json", "registered.json"))
    tape_path.write_text(json.dumps(tape), encoding="utf-8")
    plan_path.write_text(plan.model_dump_json(), encoding="utf-8")
    assert main(["register", "--plan", str(plan_path), "--tape", str(tape_path), "--output", str(plan_receipt)]) == 0
    assert main(["run", "--registration", str(plan_receipt), "--tape", str(tape_path)]) == 0
    result_path = plan_receipt.with_suffix(".result.json")
    result = json.loads(result_path.read_bytes())
    with pytest.raises(SystemExit):
        main(["run", "--registration", str(plan_receipt), "--tape", str(tape_path)])
    assert json.loads(result_path.read_bytes()) == result
    assert result["status"] == "sealed" and all(fold["verdict"] == "passed" for fold in result["folds"])
    choices = [fold["selected"] for fold in result["folds"]]
    assert all(len(fold["training"]["arms"]) == 3 for fold in result["folds"])
    assert all(list(fold["validation"]["arms"]) == [str(choice)] for choice, fold in zip(choices, result["folds"]))
    assert len(result["final"]["holdout"]["arms"]) == 1
    assert main(["verify", "--report", str(result_path), "--tape", str(tape_path)]) == 0
    with pytest.raises(ValueError, match="隔离演练"):
        review_sealed(result, tape, lambda: pytest.fail("fixture must not invoke a model"))
    result["folds"][0]["validation"]["benchmark"]["equity"][0]["value"] += 1
    assert verify_validation(tape, result)["first_difference"]["path"].endswith(".equity[0].value")
    failing = plan.model_copy(update={"min_excess": 1})
    withheld = validate_momentum(tape, register(failing, tape))
    assert withheld["status"] == "holdout_not_qualified" and withheld["final"] is None
    with pytest.raises(ValueError, match="通过指纹校验"):
        review_sealed(withheld, tape, lambda: pytest.fail("unqualified result must not invoke a model"))
