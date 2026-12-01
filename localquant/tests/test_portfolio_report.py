from datetime import date, timedelta
import json

import pytest

from strategies.portfolio_report import build_portfolio_report


def test_cost_and_profit_bridge_from_the_same_fills_and_across_months():
    first, second = "2025-06-30", "2025-07-01"
    orders = [
        {"date": first, "code": "600001", "side": "buy", "quantity": 10, "price": 11, "fees": 2, "status": "simulated_fill"},
        {"date": second, "code": "600001", "side": "sell", "quantity": 10, "price": 12, "fees": 3, "status": "simulated_fill"},
        {"date": second, "code": "600002", "side": "buy", "status": "blocked", "reason": "suspended"},
    ]
    equity = [{"date": first, "cash": 888, "value": 1008}, {"date": second, "cash": 1005, "value": 1005}]
    report = {"initial_cash": 1000, "arms": {"market": {"equity": equity, "orders": orders}}}
    inputs = {"data": {"stocks": {"600001": {first: {"open": 10, "close": 12}, second: {"open": 13, "close": 12}}}}}
    arm = build_portfolio_report(report, inputs)["arms"]["market"]
    perf, trades = arm["performance"], arm["trades"]
    assert perf["net_return"] == pytest.approx(0.005)
    assert perf["gross_return_same_fills"] == pytest.approx(0.03)
    assert perf["monthly"]["2025-06"]["return"] == pytest.approx(0.008)
    assert perf["monthly"]["2025-07"]["return"] == pytest.approx(1005 / 1008 - 1)
    assert perf["max_drawdown"] == pytest.approx(1 - 1005 / 1008)
    assert perf["longest_drawdown_sessions"] == 1
    assert perf["annualized_return"] is None and perf["var_95"] is None
    assert (trades["explicit_fees_cny"], trades["slippage_cny"]) == (5, 20)
    assert trades["fill_rate"] == pytest.approx(2 / 3)
    assert trades["two_way_turnover_on_initial_cash"] == pytest.approx(0.23)
    assert trades["market_impact"]["cost_cny_by_bps"]["10"] == pytest.approx(0.23)
    assert trades["blocked_by_reason"] == {"suspended": 1}
    assert trades["realized_sell"]["expected_pnl_per_sell_cny"] == pytest.approx(5)
    assert arm["exposure"]["average_stock_weight"] == pytest.approx(120 / 1008 / 2)


def test_common_session_risk_and_benchmark_regression():
    equity, benchmark = [], {}
    nav = index = 1000
    for i in range(100):
        day = (date(2025, 1, 1) + timedelta(days=i)).isoformat()
        r = -0.01 if i % 4 == 0 else 0.01
        benchmark[day] = {"open": index, "close": index * (1 + r)}
        index = benchmark[day]["close"]
        nav *= 1 + 0.001 + 2 * r
        equity.append({"date": day, "value": nav})
    report = {"initial_cash": 1000, "arms": {"market": {"equity": equity, "orders": []}}}
    result = build_portfolio_report(report, {"data": {"index": benchmark}})["arms"]["market"]
    relative = result["relative"]
    assert relative["beta"] == pytest.approx(2)
    assert relative["alpha_annualized"] == pytest.approx(0.252)
    assert relative["correlation"] == pytest.approx(1)
    assert relative["excess_return"] == pytest.approx((nav - index) / 1000)
    assert result["performance"]["var_95"] == pytest.approx(0.019)
    assert result["performance"]["es_95"] == pytest.approx(0.019)
    assert result["performance"]["annualized_return"] == pytest.approx((nav / 1000) ** 2.52 - 1)


def test_unknown_costs_actions_and_stale_marks_keep_distinct_reasons():
    days = [(date(2025, 1, 1) + timedelta(days=i)).isoformat() for i in range(30)]
    equity = [{"date": day, "value": 1000} for day in days]
    report = {"initial_cash": 1000, "arms": {"market": {"equity": equity}}}
    flat = build_portfolio_report(report, {})["arms"]["market"]
    assert flat["status"] == "cash_only" and flat["trades"]["fill_rate"] is None
    assert flat["performance"]["unavailable"]["sharpe"] == "zero_volatility"
    assert flat["performance"]["unavailable"]["calmar"] == "zero_drawdown"
    arm = report["arms"]["market"]
    arm["orders"] = [{"date": days[0], "code": "600001", "side": "buy", "quantity": 1,
                     "price": 10, "fees": 1, "status": "simulated_fill"}]
    arm["corporate_actions"] = [{"type": "cash_delivery", "date": days[1]}]
    result = build_portfolio_report(report, {})["arms"]["market"]
    assert result["trades"]["slippage_cny"] is None
    assert result["trades"]["realized_sell"]["status"] == "corporate_action_or_settlement"
    assert result["performance"]["unavailable"]["gross_return_same_fills"] == "missing_opening_reference"
    assert result["exposure"]["status"] == "missing_position_mark"
    equity[3]["unsettled_positions"] = [{"code": "600001"}]
    assert build_portfolio_report(report, {})["arms"]["market"]["status"] == "unqualified_equity"


def test_opening_an_old_workbench_report_does_not_rewrite_its_archive(tmp_path):
    from web.strategy_jobs import ResearchJobs

    jobs = ResearchJobs(tmp_path / "jobs", tmp_path / "db")
    job_id = "a" * 32
    folder = jobs.root / job_id
    folder.mkdir(parents=True)
    (folder / "state.json").write_text('{"status": "completed"}', encoding="utf-8")
    path = folder / "report.json"
    before = json.dumps({"initial_cash": 1000, "arms": {"sma": {
        "orders": [], "equity": [{"date": "2025-01-02", "value": 1000}]}}}).encode("utf-8")
    path.write_bytes(before)
    try:
        assert "portfolio_report" not in jobs.report(job_id)
        summary = jobs.report(job_id, include_portfolio=True)["portfolio_report"]
        assert summary["origin"] == "derived_archive"
        assert summary["arms"]["sma"]["status"] == "cash_only"
        assert path.read_bytes() == before
    finally:
        jobs.workers.shutdown()
