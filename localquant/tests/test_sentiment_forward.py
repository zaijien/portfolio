from dataclasses import dataclass
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from agents.sentiment_agent import DailyInput
from agents.strategy_research import save_report
from quant.market import Calendar
from scripts import run_sentiment_forward
from store.timeutil import parse_ts
from strategies import sentiment_forward
from strategies.sentiment_forward import ForwardPlan, continuing_ledger, read_json, register_forward
from strategies.sentiment_forward_review import read_sealed, review_forward
from strategies.sentiment_study import StudyPlan, decision_digest, digest, register
from strategies.weekly_research import Signal, StrategyRules


DAY1 = "2026-11-20"
DAY2 = "2026-11-27"
A, B = "600048", "603019"
MARKET_DAYS = [DAY1, *[f"2026-11-{day}" for day in range(23, 28)], "2026-11-30", "2026-12-01"]


def daily(day: str, *, a_open=10.0, a_close=10.0) -> DailyInput:
    return DailyInput.model_validate({
        "trade_date": day, "market": "SSE", "quote_source": "test",
        "quote_observed_at": f"{day}T17:10:00+08:00", "benchmark": "sse", "benchmark_change": 0,
        "groups": [{"id": "000006", "label": "test", "kind": "industry", "codes": [A, B],
                    "membership_source": "test", "membership_known_at": "2026-10-15T10:00:00+08:00",
                    "effective_from": "2026-10-15"}],
        "quotes": {
            A: {"change": a_close / 10 - 1, "amount_cny": 1_000_000, "open_price": a_open, "close_price": a_close},
            B: {"change": 0, "amount_cny": 1_000_000, "open_price": 10, "close_price": 10},
        },
    })


def decision(day, execution, baseline, trend, sentiment):
    snapshot = {"mode": "prospective", "trade_date": day, "captured_at": f"{day}T18:02:00+08:00",
                "planned_execution": execution, "protocol": {}, "inputs": {}, "inputs_sha256": digest({}),
                "arms": {key: {"selected": codes} for key, codes in (
                    ("baseline", baseline), ("industry_trend", trend), ("industry_sentiment", sentiment),
                )}}
    snapshot["decision_sha256"] = decision_digest(snapshot)
    return {"status": "ready", "date": day, "planned_execution": execution, "snapshot": snapshot}


def test_two_weeks_keep_cash_and_positions_and_never_duplicate_orders():
    config = ForwardPlan(sector=StudyPlan(assignment={A: "000006", B: "930713"}, top_n=1),
                         baseline=StrategyRules(top_n=1))
    plan = {"config": config.model_dump(), "initial_cash": 100_000.0}
    decisions = [decision(DAY1, "2026-11-23", [A], [A], [A]),
                 decision(DAY2, "2026-11-30", [A], [B], [A])]
    tape = {day: daily(day) for day in MARKET_DAYS}
    tape["2026-11-30"] = daily("2026-11-30", a_open=9.0, a_close=9.0)
    tape["2026-12-01"] = daily("2026-12-01", a_open=9.1, a_close=9.1)
    report = continuing_ledger(plan, decisions, MARKET_DAYS, tape)
    assert continuing_ledger(plan, decisions, MARKET_DAYS, tape) == report
    baseline = report["arms"]["baseline"]
    assert len([row for row in baseline["orders"] if row["status"] == "simulated_fill"]) == 1
    assert baseline["equity"][-1]["positions"][A] == baseline["equity"][0]["positions"][A]
    switching = report["arms"]["industry_trend"]
    assert any(row["reason"] == "limit_down" for row in switching["orders"] if row["status"] == "blocked")
    assert switching["equity"][-1]["positions"][A] > 0
    assert report["eligible_weeks"] == 1
    del tape["2026-11-30"]
    provisional = continuing_ledger(plan, decisions, MARKET_DAYS, tape)
    assert provisional["status"] == "provisional" and provisional["through"] == DAY2
    assert provisional["missing_session"] == "2026-11-30"


def test_scheduled_collection_logs_failure_and_deduplicates_success(tmp_path, monkeypatch):
    monkeypatch.setattr(run_sentiment_forward, "now", lambda: parse_ts("2026-11-23T16:45:00+08:00"))
    monkeypatch.setattr(run_sentiment_forward, "timed_daily", lambda *args: None)

    def failed(root, **kwargs):
        raise RuntimeError("source unavailable")

    monkeypatch.setattr(run_sentiment_forward, "collect", failed)
    assert run_sentiment_forward.run(tmp_path, "collect")["status"] == "failed"
    saved = list((tmp_path / "operations").glob("*.json"))
    assert len(saved) == 1 and "source unavailable" in saved[0].read_text(encoding="utf-8")
    monkeypatch.setattr(run_sentiment_forward, "timed_daily", lambda *args: object())
    assert run_sentiment_forward.run(tmp_path, "collect")["status"] == "already_collected"


def test_finalize_freezes_only_timely_announcement_signals(tmp_path, monkeypatch):
    last = date(2026, 11, 27)
    dates = [last - timedelta(days=offset) for offset in range(32, -1, -1)]
    days = [value.isoformat() for value in dates if value.weekday() < 5][-21:]
    following = "2026-11-30"
    codes = [A, B, "600002", "600003", "600004"]
    tape = {}
    for day in days:
        row = daily(day)
        row.groups[0].codes = codes
        row.benchmark_close = 100
        for code in codes[2:]:
            row.quotes[code] = row.quotes[A]
        tape[day] = row
    plan = ForwardPlan(sector=StudyPlan(assignment={A: "000006", B: "000006"}, top_n=1),
                       baseline=StrategyRules(top_n=1))
    registered = parse_ts("2026-11-24T10:00:00+08:00")
    study = {"id": "proof", "config": plan.model_dump(), "registered_at": registered.isoformat(),
             "sector_protocol": register(plan.sector, registered_at=registered)}
    source = SimpleNamespace(verified=True, version="verified", calendar=Calendar(days),
                             coverage=SimpleNamespace(verified_version=lambda *args: "verified"))
    monkeypatch.setattr(sentiment_forward, "timed_daily", lambda root, day: tape.get(day))
    received = [
        Signal("timely", A, parse_ts(f"{last}T17:59:00+08:00"), 1, "test"),
        Signal("late", B, parse_ts(f"{last}T18:00:01+08:00"), 1, "test"),
    ]
    monkeypatch.setattr(sentiment_forward, "_announcement_signals", lambda *args: (received, {}))
    stamp = parse_ts(f"{last}T18:02:00+08:00")
    result = sentiment_forward.record_decision(tmp_path, study, days[-1], source, tmp_path / "test.db", stamp)
    assert result["status"] == "ready" and result["planned_execution"] == following
    assert result["announcement_ids"] == ["timely"]
    assert result["snapshot"]["inputs"]["baseline"]["scores"] == {A: 0.03, B: 0}
    repeated = sentiment_forward.record_decision(tmp_path, study, days[-1], source, tmp_path / "test.db", stamp)
    assert repeated["snapshot"]["decision_sha256"] == result["snapshot"]["decision_sha256"]


def test_forward_review_runs_only_after_end_and_preserves_seal(tmp_path, monkeypatch):
    save_report(tmp_path / "preview" / "sample-real-roster.json", {"memberships": {
        "000006": {"latest": {"sse_a_codes": [A]}},
    }})
    plan = ForwardPlan(sector=StudyPlan(assignment={A: "000006"}, top_n=1),
                       baseline=StrategyRules(top_n=1), end_on="2026-11-27")
    started = parse_ts("2026-11-19T10:00:00+08:00")
    study = register_forward(tmp_path, plan, started)
    study_id = study["id"]
    directory = tmp_path / "forward" / study_id
    save_report(directory / "decisions" / f"{DAY1}.json", decision(DAY1, "2026-11-23", [A], [A], [A]))
    source = SimpleNamespace(verified=True, calendar=Calendar(MARKET_DAYS))
    monkeypatch.setattr(run_sentiment_forward, "load_sentiment_calendar", lambda root: source)
    monkeypatch.setattr(run_sentiment_forward, "timed_daily", lambda root, day: daily(day))
    monkeypatch.setattr(run_sentiment_forward, "db_file", lambda settings: tmp_path / "test.db")

    def unavailable():
        pytest.fail("locked review must not create a model adapter")

    run_sentiment_forward._finalize(tmp_path, parse_ts("2026-11-26T18:02:00+08:00"))
    with pytest.raises(ValueError, match="本轮尚未结束"):
        review_forward(tmp_path, study_id, unavailable)
    status = run_sentiment_forward._finalize(tmp_path, parse_ts(f"{DAY2}T18:02:00+08:00"))
    assert status["studies"][study_id]["status"] == "sealed"
    seal = (directory / "sealed.json").read_bytes()
    bundle = read_sealed(tmp_path, study_id)
    assert bundle["ledger"]["through"] == DAY2
    assert bundle["ledger"]["eligible_weeks"] == 1
    assert [row["date"] for row in bundle["decisions"]] == [DAY1]

    @dataclass
    class Metadata:
        model: str = "test"

    class FakeAdapter:
        def analyze(self, prompt, context, document, schema):
            assert "decision:2026-11-20" in document
            return schema(summary="复核样本", findings=[
                {"title": "复核", "evidence_ids": [self.reference], "reproduction": "比对订单", "impact": "无"}
            ]), Metadata()

    monkeypatch.setattr("agents.schemas.now", lambda: parse_ts("2026-11-30T18:02:00+08:00"))
    adapter = FakeAdapter()
    adapter.reference = "nonexistent"
    with pytest.raises(ValueError, match="不存在的编号"):
        review_forward(tmp_path, study_id, lambda: adapter)
    adapter.reference = "decision:2026-11-20"
    record = review_forward(tmp_path, study_id, lambda: adapter)
    assert record["report"]["findings"][0]["evidence_ids"] == [adapter.reference]
    assert review_forward(tmp_path, study_id, unavailable) == record
    repeated = run_sentiment_forward._finalize(tmp_path, parse_ts("2026-11-30T18:02:00+08:00"))
    assert repeated["studies"][study_id]["status"] == "sealed"
    assert (directory / "sealed.json").read_bytes() == seal
    assert not (directory / "ledger" / "2026-11-30.json").exists()

    sealed_path = directory / "sealed.json"
    sealed_path.write_bytes(seal.replace(b'"through": "2026-11-27"', b'"through": "2026-11-30"'))
    with pytest.raises(ValueError, match="指纹不一致"):
        review_forward(tmp_path, study_id, unavailable)


def test_forward_experiment_without_a_decision_aborts_at_end(tmp_path, monkeypatch):
    save_report(tmp_path / "preview" / "sample-real-roster.json",
                {"memberships": {"000006": {"latest": {"sse_a_codes": [A]}}}})
    plan = ForwardPlan(sector=StudyPlan(assignment={A: "000006"}, top_n=1),
                       baseline=StrategyRules(top_n=1), end_on=DAY2)
    study = register_forward(tmp_path, plan, parse_ts("2026-11-19T10:00:00+08:00"))
    source = SimpleNamespace(verified=True, calendar=Calendar(MARKET_DAYS))
    monkeypatch.setattr(run_sentiment_forward, "load_sentiment_calendar", lambda root: source)
    monkeypatch.setattr(run_sentiment_forward, "timed_daily", lambda *args: None)
    monkeypatch.setattr(sentiment_forward, "timed_daily", lambda *args: None)
    monkeypatch.setattr(run_sentiment_forward, "db_file", lambda settings: tmp_path / "test.db")

    stamp = parse_ts(f"{DAY2}T18:02:00+08:00")
    outcome = run_sentiment_forward._finalize(tmp_path, stamp)["studies"][study["id"]]
    directory = tmp_path / "forward" / study["id"]
    assert outcome["status"] == "aborted"
    assert read_json(directory / "aborted.json")["ledger"]["eligible_weeks"] == 0
    assert not (directory / "sealed.json").exists()
    assert run_sentiment_forward._finalize(tmp_path, stamp)["studies"][study["id"]] == outcome
    with pytest.raises(ValueError, match="本轮已中止"):
        review_forward(tmp_path, study["id"], lambda: pytest.fail("review should stay locked"))


def test_changed_runner_revision_cannot_continue_registered_round(tmp_path, monkeypatch):
    save_report(tmp_path / "preview" / "sample-real-roster.json",
                {"memberships": {"000006": {"latest": {"sse_a_codes": [A]}}}})
    plan = ForwardPlan(sector=StudyPlan(assignment={A: "000006"}, top_n=1),
                       baseline=StrategyRules(top_n=1), end_on=DAY2)
    study = register_forward(tmp_path, plan, parse_ts("2026-11-19T10:00:00+08:00"))
    monkeypatch.setattr(run_sentiment_forward, "execution_revision", lambda: "changed")
    monkeypatch.setattr(run_sentiment_forward, "load_sentiment_calendar", lambda root: SimpleNamespace(verified=True))
    stamp = parse_ts(f"{DAY2}T18:02:00+08:00")
    report = run_sentiment_forward._finalize(tmp_path, stamp)["studies"][study["id"]]
    assert report["status"] == "blocked"
    assert "登记版本不一致" in report["reason"]
    directory = tmp_path / "forward" / study["id"]
    assert read_json(directory / "plan.json") == study
    assert not (directory / "sealed.json").exists()
