from copy import deepcopy
import json

import pytest

from scripts.run_all_a_benchmark import main
from strategies.all_a_adjudication import AllAStudyPlan, register_study, run_holdout, run_rolling
from strategies.all_a_benchmark import freeze, replay
from strategies.all_a_evidence import BenchmarkRequest, EvidenceSet
from test_all_a_benchmark import proof, trial


def study(*, initial_cash=100_000, scope="sample"):
    days, history = trial()

    def window(start, end):
        return {"start": days[start], "end": days[end]}

    def tape(start, stop):
        data = deepcopy(history)
        data["scope"] = scope
        for name in ("quotes", "openings", "statuses", "rosters"):
            data[name] = {key: {day: row for day, row in series.items() if day <= days[stop]}
                          for key, series in data[name].items()}
        request = BenchmarkRequest(**window(start, stop), initial_cash=initial_cash)
        return freeze(request, EvidenceSet.model_validate(data))

    roll, holdout = tape(60, 85), tape(91, 103)
    plan = AllAStudyPlan(
        purpose="engineering", hypothesis="fixed baseline", failure_condition="one eligibility or risk gate fails",
        development=window(60, 64),
        rolling=[{"train": window(60, 64), "validation": window(65, 69)},
                 {"train": window(60, 69), "validation": window(70, 85)}],
        holdout=window(91, 103), holdout_tape_sha256=holdout["sha256"],
        min_excess=-1, max_drawdown=1, min_decision_coverage=1, min_order_fill_rate=0.1,
        min_initial_entry_coverage=0.1,
    )
    return days, plan, roll, holdout


def test_study_cli_locks_two_tapes_and_reports_first_ledger_difference(tmp_path, capsys):
    days, plan, rolling_tape, holdout_tape = study()
    paths = {}
    for name, value in (("tape", rolling_tape), ("holdout-tape", holdout_tape), ("plan", plan.model_dump(mode="json"))):
        paths[name] = tmp_path / f"{name}.json"
        paths[name].write_text(json.dumps(value), encoding="utf-8")
    for name in ("registration", "rolling-report", "report"):
        paths[name] = tmp_path / f"{name}.json"

    def invoke(command, *flags):
        return main([command, *(entry for flag in flags for entry in (f"--{flag}", str(paths[flag])))])

    assert invoke("register-study", "tape", "plan", "registration") == 0
    paths["report"] = paths["rolling-report"]
    assert invoke("judge-rolling", "tape", "registration", "report") == 0
    assert invoke("verify-rolling", "tape", "registration", "report") == 0
    rolling = json.loads(paths["rolling-report"].read_bytes())
    first = rolling["windows"][0]["train"]["outcome"]["momentum"]
    decision = first["decisions"][0]
    assert (decision["lookback_date"], decision["date"], decision["execution_date"]) == (days[0], days[60], days[61])
    assert decision["selected"] == ["BSE:920002@2024-01-02", "SSE:600002@2024-01-02"]
    orders = first["orders"]
    assert first["equity"][1]["cash"] == pytest.approx(
        100_000 - sum(row["quantity"] * row["price"] + row["fees"] for row in orders))
    assert rolling["windows"][1]["validation"]["coverage"]["benchmark"]["initial_selected"] == 6

    paths["report"] = tmp_path / "holdout-result.json"
    flags = ("tape", "registration", "holdout-tape", "rolling-report", "report")
    paths["trial-ledger"] = tmp_path / "holdout-trials.db"
    assert invoke("judge-holdout", *flags, "trial-ledger") == 0
    assert invoke("verify-holdout", *flags) == 0
    existing = paths["report"]
    paths["report"] = tmp_path / "second-holdout-result.json"
    with pytest.raises(SystemExit) as repeated:
        invoke("judge-holdout", *flags, "trial-ledger")
    assert repeated.value.code == 1 and not paths["report"].exists()
    paths["report"] = existing
    report = json.loads(paths["report"].read_bytes())
    report["result"]["outcome"]["momentum"]["equity"][0]["cash"] += 1
    paths["report"] = tmp_path / "holdout-result-altered.json"
    paths["report"].write_text(json.dumps(report), encoding="utf-8")
    assert invoke("verify-holdout", *flags) == 1
    assert "$.result.outcome.momentum.equity[0].cash" in capsys.readouterr().out


def test_study_refuses_holdout_when_rolling_falls_short_or_report_is_changed():
    _, plan, tape, _ = study(initial_cash=1_000)
    receipt = register_study(tape, plan)
    rolling = run_rolling(tape, receipt)
    assert rolling["status"] == "failed"
    assert all(window["validation"]["coverage"]["benchmark"]["initial_entry_coverage"] == 0
               for window in rolling["windows"])

    def unopened():
        pytest.fail("不得读取最终留出")

    with pytest.raises(ValueError, match="才能读取"):
        run_holdout(tape, receipt, rolling, unopened)
    _, plan, tape, _ = study()
    receipt = register_study(tape, plan)
    rolling = run_rolling(tape, receipt)
    modified = {**rolling, "sha256": "f" * 64}
    with pytest.raises(ValueError, match="才能读取"):
        run_holdout(tape, receipt, modified, unopened)
    with pytest.raises(ValueError, match="留出资料指纹"):
        run_holdout(tape, receipt, rolling, lambda: tape)
    altered_plan = deepcopy(receipt)
    altered_plan["plan"]["min_order_fill_rate"] = 0.2
    with pytest.raises(ValueError, match="登记指纹不一致"):
        run_rolling(tape, altered_plan)


def test_study_isolation_and_missing_full_market_members():
    days, plan, tape, _ = study()
    with pytest.raises(ValueError, match="正式验证需要全市场"):
        register_study(tape, plan.model_copy(update={"purpose": "formal"}))
    evidence = deepcopy(tape["evidence"])
    sample = next(iter(evidence["quotes"].values()))
    sample[days[91]] = {**sample[days[85]], "evidence": proof(days[91])}
    leaked = freeze(BenchmarkRequest(**tape["request"]), EvidenceSet.model_validate(evidence))
    with pytest.raises(ValueError, match="逐日观察资料"):
        register_study(leaked, plan)
    overlaps = plan.model_dump(mode="json")
    overlaps["holdout"]["start"] = days[85]
    with pytest.raises(ValueError, match="最终留出"):
        AllAStudyPlan.model_validate(overlaps)
    _, plan, tape, _ = study(scope="full_market")
    result = run_rolling(tape, register_study(tape, plan))
    assert result["status"] == "data_blocked"
    assert result["windows"][0]["validation"]["outcome"]["issues"][0]["check"] == "full_universe_coverage_unverified"


def test_benchmark_rebalance_clock_skips_a_market_holiday():
    days, data = trial()
    for calendar in data["calendars"].values():
        calendar["sessions"] = [session for session in calendar["sessions"] if session != days[72]]
    scope = BenchmarkRequest(start=days[60], end=days[-1])
    outcome = replay(freeze(scope, EvidenceSet.model_validate(data)))
    decisions = outcome["momentum"]["decisions"]
    assert [row["date"] for row in decisions] == [days[60], days[81], days[101]]
    assert decisions[1]["execution_date"] == days[82]
    assert decisions[1]["lookback_date"] == days[20]
    assert outcome["benchmark"]["decisions"][1]["date"] == days[81]
