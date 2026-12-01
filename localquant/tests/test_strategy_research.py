from dataclasses import replace
from datetime import date, timedelta
import json
import sqlite3
from threading import Event
from time import monotonic, sleep

import httpx
import pytest
from pydantic import ValidationError

from agents.strategy_research import ResearchPlan, propose_plan, render_research_reply, research, save_report
from models.deepseek import DeepSeekAdapter
from quant import market
from scripts.verify_strategy_archive import replay_market_report
from store.timeutil import parse_ts
from strategies import research_data
from strategies.research_data import _announcement_signals
from strategies.weekly_research import Bar, ReplayData, Signal, StrategyRules, _fill, run_weekly
from web import strategy_jobs


def fixture_data() -> ReplayData:
    dates = [date(2025, 2, 3) + timedelta(days=offset) for offset in range(26)]
    days = [day.isoformat() for day in dates if day.weekday() < 5]
    index = {day: Bar(100, 100) for day in days}
    stocks = {
        "600001": {day: Bar(10 + i * 0.01, 10 + i * 0.01) for i, day in enumerate(days)},
        "600002": {day: Bar(10, 10) for day in days},
    }
    stock = "600002"
    announcement = Signal("news-1", stock, parse_ts("2025-02-14T16:00:00+08:00"), 1, "announcement")
    expired = Signal("expired", stock, parse_ts("2025-02-21T10:00:00+08:00"),
                     -1, "announcement", "2025-02-21")
    mood = Signal("sentiment-1", stock, parse_ts("2025-02-20T10:00:00+08:00"), -1, "example")
    return ReplayData(days, stocks, index, [announcement, expired], [mood])


def test_workbench_quote_preflight_reports_missing_stock_and_index_without_touching_db(tmp_path, monkeypatch):
    from types import SimpleNamespace

    days = [(date(2025, 2, 3) + timedelta(days=offset)).isoformat()
            for offset in range(49) if offset % 7 < 5]
    source = SimpleNamespace(
        verified=True, version="test", calendar=SimpleNamespace(dates=days),
        coverage=SimpleNamespace(verified_version=lambda *args: "test"),
    )
    monkeypatch.setattr(research_data, "load_calendar_source", lambda _: source)
    missing = {"1.600002": days[-2], market.INDEX_SECID: days[0]}
    checked = []

    def cached(symbols, sessions):
        checked.append(symbols)
        return {symbol: {
            "bars": [{"date": day, "open": 10, "close": 10} for day in sessions if day != missing.get(symbol)],
            "missing_dates": [missing[symbol]] if symbol in missing else [],
            "conflict_dates": [missing[symbol]] if symbol == "1.600002" else [],
        } for symbol in symbols}

    monkeypatch.setattr(strategy_jobs, "read_cached_quotes", cached)
    db = tmp_path / "missing.db"
    scope = strategy_jobs.ResearchScope(stocks=["600001", "600002"], start=days[20], end=days[-1])
    blocked = strategy_jobs.check_quote_coverage(scope, db)
    assert blocked["status"] == "blocked"
    assert blocked["market"]["missing_dates"] == [days[0]]
    assert blocked["stocks"]["600002"]["conflict_dates"] == [days[-2]]
    assert blocked["warmup_sessions"] == 20
    missing.pop(market.INDEX_SECID)
    assert strategy_jobs.check_quote_coverage(scope, db)["status"] == "partial"
    daily = scope.model_copy(update={"stocks": ["600001"], "comparison": "sma_cross"})
    ready = strategy_jobs.check_quote_coverage(daily, db)
    assert ready["status"] == "ready"
    assert ready["market"] is None and checked[-1] == ["1.600001"]
    assert not db.exists()


@pytest.mark.parametrize("codes", [["600001"], ["600001", "600002"]])
def test_market_only_replay_matches_frozen_inputs(codes):
    data = fixture_data()
    data = replace(data, stocks={code: data.stocks[code] for code in codes})
    plan = ResearchPlan(hypothesis="价格对照", rules=StrategyRules(lookback=5, top_n=1))
    report = research(data, {}, start="2025-02-10", end="2025-02-28", goal="",
                      initial_cash=10_000, approved_plan=plan, comparison="market_only", single_stock_trend=len(codes) == 1)
    assert list(report["arms"]) == ["market"]
    assert report["model_calls"] == {}
    assert replay_market_report(report)["status"] == "matched"
    report["arms"]["market"]["equity"][0]["value"] += 1
    assert replay_market_report(report)["section"] == "equity"


def test_cost_attribution_reconciles_fills_and_keeps_pool_benchmark_composition():
    data = fixture_data()
    plan = ResearchPlan(hypothesis="归因", rules=StrategyRules(lookback=5, top_n=1))
    kwargs = dict(start="2025-02-10", end="2025-02-28", goal="", initial_cash=10_000,
                  approved_plan=plan, comparison="market_only")
    report = research(data, {}, **kwargs)
    summary = report["performance_attribution"]
    account = summary["arms"]["market"]
    assert account["fees_cny"] == pytest.approx(report["arms"]["market"]["metrics"]["fees"])
    assert account["slippage_cny"] > 0
    assert account["gross_return"] - account["net_return"] == pytest.approx(
        (account["fees_cny"] + account["slippage_cny"]) / 10_000
    )
    assert summary["buy_and_hold"]["filled_stocks"] == 2
    assert account["excess_vs_pool"] == pytest.approx(account["net_return"] - summary["buy_and_hold"]["net_return"])
    assert summary["index"]["price_return"] == 0
    data.stocks["600002"].pop("2025-02-10")
    summary = research(data, {}, **kwargs)["performance_attribution"]
    assert summary["buy_and_hold"] == {"status": "unavailable", "missing_quotes": {"600002": ["2025-02-10"]}}
    assert "excess_vs_pool" not in summary["arms"]["market"]


def test_weekly_benchmark_quantities_are_frozen_before_open():
    from strategies.return_attribution import buy_and_hold
    data = fixture_data()
    sessions = [day for day in data.days if day >= "2025-02-10"]
    original = buy_and_hold(data, sessions, 100_000)
    first = sessions[0]
    data.stocks["600001"][first] = Bar(10.4, 10.4)
    changed = buy_and_hold(data, sessions, 100_000)
    assert [(row["requested"], row["sizing_price"]) for row in original["orders"]] == [
        (row["requested"], row["sizing_price"]) for row in changed["orders"]]
    assert original["orders"][0]["price"] != changed["orders"][0]["price"]


def test_four_arm_research_keeps_sentiment_available_when_announcement_is_missing():
    data = fixture_data()
    plan = ResearchPlan(hypothesis="独立比较", rules=StrategyRules(lookback=5, top_n=1))
    kwargs = dict(start="2025-02-10", end="2025-02-28", goal="", initial_cash=10_000,
                  approved_plan=plan, comparison="all_signals")
    result = research(data, {}, **kwargs)
    assert all(arm["status"] == "complete" for arm in result["arms"].values())
    assert len(result["comparisons"]) == 5
    result = research(replace(data, announcements=[]), {}, **kwargs)
    assert result["arms"]["market"]["status"] == result["arms"]["market_sentiment"]["status"] == "complete"
    assert result["arms"]["announcement"]["status"] == result["arms"]["sentiment"]["status"] == "blocked"
    assert [(row["baseline"], row["candidate"]) for row in result["comparisons"]] == [("market", "market_sentiment")]


def test_weekly_replay_uses_only_visible_signals_and_next_open():
    data = fixture_data()
    outcome = run_weekly(data, "2025-02-10", StrategyRules(lookback=5, top_n=1), "announcement", 10_000)
    first, second = outcome["decisions"]
    assert first["as_of"] == "2025-02-14T15:00:00+08:00"
    assert first["applied_signal_ids"] == []
    assert second["applied_signal_ids"] == ["news-1"]
    assert list(first["targets"]) == ["600001"]
    assert list(second["targets"]) == ["600002"]
    assert outcome["orders"][0]["date"] == "2025-02-17"
    assert all(row["cash"] >= 0 for row in outcome["equity"])
    assert outcome["metrics"]["fees"] > 0


def test_weekly_replay_blocks_an_order_at_the_opening_limit():
    data = fixture_data()
    data.stocks["600001"]["2025-02-17"] = Bar(11.10, 11.10)
    outcome = run_weekly(data, "2025-02-10", StrategyRules(lookback=5, top_n=1), "market", 10_000)
    order = outcome["orders"][0]
    assert order["date"] == "2025-02-17"
    assert order["status"] == "blocked"
    assert order["reason"] == "limit_up"


def test_missing_held_quote_freezes_ranked_rebalance_and_marks_valuation():
    data = fixture_data()
    held_code = "600001"
    data.stocks[held_code].pop("2025-02-21")
    rules = StrategyRules(lookback=5, top_n=1)
    outcome = run_weekly(data, "2025-02-10", rules, "market", 10_000)
    decisions = outcome["decisions"]
    assert decisions[-1]["status"] == "skipped"
    assert decisions[-1]["missing_held_codes"] == [held_code]
    assert decisions[-1]["targets"] == {held_code: outcome["orders"][0]["quantity"]}
    assert len(outcome["orders"]) == 1
    mark = next(row for row in outcome["equity"] if row["date"] == "2025-02-21")
    assert mark["stale_codes"] == [held_code]

    data.index["2025-02-21"] = Bar(99, 99)
    risk_off = run_weekly(data, "2025-02-10", rules, "market", 10_000)
    assert risk_off["decisions"][-1]["targets"] == {}
    assert risk_off["orders"][-1]["side"] == "sell"


def test_resume_requires_reference_and_st_limit_uses_execution_date():
    day = "2025-02-17"
    prior_day = "2025-02-14"
    unknown = _fill(day, "600001", "buy", 100, 10_000, prior_day, {day: Bar(10.50, 10.50)})
    assert unknown["reason"] == "missing_open_or_previous_close"

    quote = Bar(10.50, 10.50, reference_close=10.0, risk_warning=True)
    old = _fill(day, "600001", "buy", 100, 10_000, prior_day, {day: quote})
    assert old["reason"] == "limit_up" and old["limit_pct"] == 0.05

    day = "2026-07-06"
    resumed = _fill(day, "600001", "buy", 100, 10_000, "2026-07-03", {day: quote})
    assert resumed["status"] == "simulated_fill"
    assert resumed["limit_pct"] == 0.10 and resumed["reference_close"] == 10.0


def test_future_quotes_and_signals_cannot_change_prior_decision_or_fill():
    original = fixture_data()
    changed = fixture_data()
    changed.stocks["600001"]["2025-02-21"] = Bar(7, 7)
    changed.announcements.append(Signal(
        "late", "600002", parse_ts("2025-02-14T15:00:01+08:00"), 1, "audit",
    ))
    rules = StrategyRules(lookback=5, top_n=1)
    left = run_weekly(original, "2025-02-10", rules, "announcement", 10_000)
    right = run_weekly(changed, "2025-02-10", rules, "announcement", 10_000)
    assert left["decisions"][0] == right["decisions"][0]
    assert left["orders"][0] == right["orders"][0]


@pytest.mark.parametrize("workbench", [False, True])
def test_planner_receives_no_test_data_or_coverage(workbench):
    def reply(request):
        messages = json.loads(request.content)["messages"]
        inputs = json.loads(messages[-1]["content"])
        assert inputs == {"goal": "测试", "stock_count": 2, "start": "2025-02-10", "end": "2025-02-28"}
        draft = {"hypothesis": "时点隔离", "rules": StrategyRules().model_dump()}
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(draft)}}]})

    adapter = DeepSeekAdapter(api_key="local-test-key", model_id="test-model", transport=httpx.MockTransport(reply))
    request = dict(start="2025-02-10", end="2025-02-28", goal="测试", adapter=adapter, workbench=workbench)
    before, _ = propose_plan(fixture_data(), {"announcements": {"secret": 9}, "sentiment_rows": 1}, **request)
    changed = fixture_data()
    changed.stocks["600001"][changed.days[-1]] = Bar(99, 99)
    after, _ = propose_plan(changed, {"announcements": {"secret": 900}, "sentiment_rows": 500}, **request)
    assert before == after


def test_agent_runs_all_arms_with_validated_model_messages(tmp_path):
    payloads = iter([
        {"hypothesis": "公告可能改变周度排序。",
         "rules": {"lookback": 5, "top_n": 1, "use_market_gate": False,
                   "announcement_weight": 0.03, "sentiment_weight": 0.02}},
        {"summary": "声称回看 30 日。", "limitations": ["合成样本"], "next_experiment": "补历史数据。"},
    ])
    requests = []

    def reply(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(next(payloads))}}]})

    adapter = DeepSeekAdapter(api_key="local-test-key", model_id="test-model",
                              transport=httpx.MockTransport(reply))
    report = research(fixture_data(), {"announcements": {}, "sentiment_rows": 1},
                      start="2025-02-10", end="2025-02-28", initial_cash=10_000,
                      goal="测试 AI 与回测接口", adapter=adapter)
    assert [row["status"] for row in report["arms"].values()] == ["complete"] * 3
    assert report["review"]["summary"] == "声称回看 30 日。"
    assert report["arms"]["sentiment"]["decisions"][1]["applied_signal_ids"] == ["news-1", "sentiment-1"]
    assert len(requests) == 2
    assert "frozen_inputs" not in requests[1]["messages"][1]["content"]
    reply = render_research_reply(report)
    parameters, ai_comment = reply.split("AI 解读（供复核）")
    for value in (
        "600001、600002", "10,000.00 元", "过去 5 个交易日", "目标持股数　1 只",
        "大盘过滤　关闭", "公告权重　0.03", "情绪权重　0.02",
        "15:00", "下一交易日开盘", "0.1000%", "0.0250%", "0.0010%", "0.0500%",
    ):
        assert value in parameters
    assert "30 日" not in parameters
    assert "30 日" in ai_comment
    report_path = tmp_path / "report.json"
    save_report(report_path, report)
    with pytest.raises(FileExistsError):
        save_report(report_path, {})
    assert json.loads(report_path.read_bytes())["inputs_sha256"] == report["inputs_sha256"]


def test_independent_sentiment_compares_to_market_without_announcements():
    data = replace(fixture_data(), announcements=[], sentiment=[
        Signal("late-first", "600002", parse_ts("2025-02-14T15:30:00+08:00"), 1, "fixture"),
    ])
    plan = ResearchPlan(hypothesis="独立验证", rules=StrategyRules(lookback=5, top_n=1))
    result = research(data, {"announcements": {}, "sentiment_rows": 1}, start="2025-02-10", end="2025-02-28",
                      initial_cash=10_000, goal="", comparison="sentiment_only", approved_plan=plan)
    assert list(result["arms"]) == ["market", "market_sentiment"]
    outcome = result["arms"]["market_sentiment"]
    assert outcome["status"] == "complete"
    assert outcome["decisions"][0] == result["arms"]["market"]["decisions"][0]
    assert outcome["decisions"][1]["applied_signal_ids"] == ["late-first"]
    assert outcome["comparison_coverage"] == {"weeks": 2, "weeks_with_signal": 1, "weeks_with_changed_targets": 1}
    assert "行情加行业情绪" in render_research_reply(result)


def test_model_plan_rejects_omitted_parameter():
    with pytest.raises(ValidationError, match="sentiment_weight"):
        ResearchPlan.model_validate({
            "hypothesis": "测试参数完整性",
            "rules": {"lookback": 20, "top_n": 2, "use_market_gate": True, "announcement_weight": 0.03},
        })


def test_workbench_freezes_inputs_requires_approval_and_reports_progress(tmp_path, monkeypatch):
    data = fixture_data()
    coverage = {"announcements": {}, "sentiment_rows": 1, "stocks": {
        "600001": {"missing_dates": []}, "600002": {"missing_dates": ["2025-02-28"]},
    }}
    monkeypatch.setattr(strategy_jobs, "load_research_data", lambda *args, **kwargs: (data, coverage))
    monkeypatch.setattr(strategy_jobs.ResearchJobs, "_evidence", lambda self, request: {})
    monkeypatch.setattr(strategy_jobs, "archive_announcements",
                        lambda db, directory, signals, coverage: save_report(directory / "index.json", {}))
    entered, release = Event(), Event()
    replay = strategy_jobs.research

    def interpose(*args, on_progress, **kwargs):
        def progress(phase):
            on_progress(phase)
            if phase == "market":
                entered.set()
                assert release.wait(4)
        return replay(*args, **kwargs, on_progress=progress)

    monkeypatch.setattr(strategy_jobs, "research", interpose)
    jobs = strategy_jobs.ResearchJobs(tmp_path / "jobs", tmp_path / "not-used.db", adapter_factory=lambda: None)
    try:
        job = jobs.create(strategy_jobs.ResearchRequest(stocks=["600001", "600002"],
                                                        start="2025-02-10", end="2025-02-28"))
        job_id = job["id"]
        limit = monotonic() + 4
        while jobs.get(job_id)["status"] == "preparing" and monotonic() < limit:
            sleep(0.02)
        assert jobs.get(job_id)["status"] == "awaiting_approval"
        with pytest.raises(FileNotFoundError):
            jobs.announcement_file(job_id, "index.json")
        assert not entered.is_set()
        with pytest.raises(FileNotFoundError):
            jobs.report(job_id)
        with pytest.raises(strategy_jobs.JobConflict, match="完成后"):
            jobs.verify_archive(job_id)
        data.stocks["600001"].clear()
        rules = StrategyRules(lookback=5, top_n=1)
        jobs.approve(job_id, rules)
        assert entered.wait(4)
        assert jobs.get(job_id)["stage"] == "market"
        with pytest.raises(strategy_jobs.JobConflict):
            jobs.approve(job_id, StrategyRules(lookback=10, top_n=1))
        release.set()
        jobs.workers.shutdown(wait=True)
        report = jobs.report(job_id)
        assert report["proposed_plan"]["rules"]["lookback"] == 20
        assert report["plan"]["rules"]["lookback"] == 5
        assert report["frozen_inputs"]["stocks"]["600001"]
        assert report["coverage"]["stocks"]["600002"]["missing_dates"] == ["2025-02-28"]
        assert report["announcement_archive"] == "announcements/index.json"
        assert report["portfolio_report"]["version"] == 1
        assert "market" in report["portfolio_report"]["arms"]
        history = jobs.trials.history(job["experiment_id"])
        assert history["status_counts"] == {"completed": 1}
        assert history["runs"][0]["strategy_id"] == jobs.get(job_id)["strategy_id"]
        assert history["runs"][0]["data_sha256"] == jobs.get(job_id)["inputs_file_sha256"]
        assert json.loads(jobs.announcement_file(job_id, "index.json")) == {}
        assert jobs.get(job_id)["status"] == "completed"
        assert jobs.verify_archive(job_id) == {"status": "verified", "issues": [], "files_checked": 3}
        report["arms"]["market"]["metrics"]["net_return"] = 9.99
        (jobs.root / job_id / "report.json").write_text(json.dumps(report), encoding="utf-8")
        check = jobs.verify_archive(job_id)
        assert check["status"] == "failed"
        assert {"check": "file_hash", "file": "report.json"} in check["issues"]
    finally:
        release.set()
        jobs.workers.shutdown(wait=True)


def test_workbench_freezes_selected_sentiment_and_keeps_evidence_locked(tmp_path, monkeypatch):
    data = replace(fixture_data(), announcements=[], sentiment=[])
    monkeypatch.setattr(strategy_jobs, "load_research_data", lambda *args, **kwargs: (
        data, {"announcements": {}, "sentiment_rows": 0, "stocks": {}, "calendar_version": "fixture"},
    ))
    jobs = strategy_jobs.ResearchJobs(tmp_path / "jobs", tmp_path / "unused", adapter_factory=lambda: None)
    try:
        request = {"stocks": ["600001", "600002"], "start": "2025-02-10", "end": "2025-02-28",
                   "comparison": "sentiment_only"}
        with pytest.raises(ValueError, match="需要选择"):
            jobs.create(strategy_jobs.ResearchRequest.model_validate(request))
        dataset = jobs.sentiment_directory / "fixture.json"
        save_report(dataset, {"name": "工序验证", "mode": "historically_reconstructed", "rows": [
            {"id": "fixed", "stock_code": "600002", "session": "2025-02-14",
             "available_at": "2025-02-14T16:00:00+08:00", "score": 0.9,
             "source": "test://fixture", "sector": "S1"},
        ]})
        job_id = jobs.create(strategy_jobs.ResearchRequest.model_validate({
            **request, "sentiment_dataset": "fixture",
        }))["id"]
        limit = monotonic() + 4
        while jobs.get(job_id)["status"] == "preparing" and monotonic() < limit:
            sleep(0.02)
        assert jobs.get(job_id)["status"] == "awaiting_approval"
        public = strategy_jobs.public_job(jobs.get(job_id))
        assert public["coverage"] == {"calendar_version": "fixture"}
        assert "evidence" not in public
        with pytest.raises(FileNotFoundError):
            jobs.sentiment_file(job_id)
        dataset.write_text("{}", encoding="utf-8")
        jobs.approve(job_id, StrategyRules(lookback=5, top_n=1))
        jobs.workers.shutdown(wait=True)
        report = jobs.report(job_id)
        assert report["arms"]["market_sentiment"]["comparison_coverage"]["weeks_with_signal"] == 1
        assert report["sentiment_archive"] == "sentiment.json"
        assert json.loads(jobs.sentiment_file(job_id))["rows"][0]["id"] == "fixed"
        assert jobs.verify_archive(job_id)["status"] == "verified"
        (jobs.root / job_id / "sentiment.json").write_text("{}", encoding="utf-8")
        with pytest.raises(ValueError, match="指纹"):
            jobs.sentiment_file(job_id)
    finally:
        jobs.workers.shutdown(wait=True)


def test_announcements_use_actual_creation_and_run_times(tmp_path):
    path = tmp_path / "history.db"
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE event(event_id, stock_code, publish_date, publish_time, publish_time_precision, ingest_time);
        CREATE TABLE run(run_id, finished_at, agent, status);
        CREATE TABLE prediction(prediction_id, event_id, run_id, created_at, as_of, information_cutoff_at,
            direction, p_up, p_down, window_start, window_end, window_status, data_version);
        INSERT INTO event VALUES ('E', '600001', '2025-02-14', '2025-02-14T13:00:00+08:00', 'minute',
                                  '2025-02-14T14:00:00+08:00');
        INSERT INTO run VALUES ('R1', '2025-02-14T16:10:00+08:00', 'news_agent', 'success'),
                              ('R2', '2026-11-17T15:00:00+08:00', 'news_agent', 'success');
    """)
    for pid, rid, created_at in (
        ("P1", "R1", "2025-02-14T16:00:00+08:00"),
        ("P2", "R2", "2026-11-17T16:00:00+08:00"),
    ):
        db.execute("""
            INSERT INTO prediction VALUES (?, 'E', ?, ?, '2025-02-14T14:00:00+08:00',
                '2025-02-14T14:00:00+08:00', 'up', 0.7, 0.1, '2025-02-17', '2025-02-24', 'valid', 'v1')
        """, (pid, rid, created_at))
    db.commit()
    db.close()
    signals, coverage = _announcement_signals(path, ["600001"], "2025-02-01", "2025-02-28")
    assert [signal.id for signal in signals] == ["P1"]
    assert signals[0].available_at == parse_ts("2025-02-14T16:10:00+08:00")
    assert coverage["after_period"] == 1
