from copy import deepcopy
from dataclasses import replace
import json

import pytest

from scripts.run_momentum_parameter_study import main
from strategies.action_ledger import fingerprint
from strategies.momentum_experiment import compare_momentum, freeze_tape
from strategies.momentum_parameter_study import ParameterPlan, register, run
from strategies.research_data import restore_inputs
from strategies.weekly_research import Bar
from test_momentum_research import sample
from web.strategy_archive import save_receipt


def inputs(*, falling_index=False):
    original, scope, _ = sample()
    data = restore_inputs(original["data"])
    days = [day for day in data.days if day <= scope.end]
    index = ({day: Bar(100 - i / 10, 100 - i / 10) for i, day in enumerate(days)}
             if falling_index else {day: data.index[day] for day in days})
    tape = freeze_tape(replace(data, days=days, index=index,
                               stocks={code: {day: bars[day] for day in days} for code, bars in data.stocks.items()}),
                       {}, "fixture", fixture_actions=[])
    plan = ParameterPlan.model_validate({
        "tape_sha256": tape["sha256"], "hypothesis": "仅比较单个参数的变化", "scope": scope,
        "reference": {"id": "reference", "lookback": 60, "top_n": 1},
        "variants": [{"id": "short", "lookback": 20, "top_n": 1},
                     {"id": "wide", "lookback": 60, "top_n": 2},
                     {"id": "gate", "lookback": 60, "top_n": 1, "use_market_gate": True}],
    })
    return tape, plan


def test_single_variable_results_match_engine_and_zero_fills_are_diagnostic():
    tape, plan = inputs(falling_index=True)
    result = run(tape, register(plan))
    assert result["status"] == "diagnostic_only"
    reference, short, wide, gate = result["outcomes"]
    assert [item["changed"] for item in result["outcomes"]] == [[], ["lookback"], ["top_n"], ["use_market_gate"]]
    old = compare_momentum(tape, plan.scope)
    assert reference["result"] == old["arms"]["60"]
    assert short["result"] == old["arms"]["20"]
    assert len(wide["result"]["decisions"][0]["selected"]) == 2
    assert gate["issues"] == ["zero_fills"]
    assert gate["fills"] == 0


def test_registration_rejects_changed_assets_and_tape_dates():
    tape, plan = inputs()
    invalid = plan.model_dump(mode="json")
    invalid["variants"][0]["top_n"] = 2
    with pytest.raises(ValueError, match="只改一个参数"):
        ParameterPlan.model_validate(invalid)
    tampered = register(plan)
    tampered["plan"]["variants"][0]["lookback"] = 120
    with pytest.raises(ValueError, match="登记指纹"):
        run(tape, tampered)
    bad = deepcopy(tape)
    bad["data"]["stocks"]["600001"]["2026-03-01"] = {"open": 1, "close": 1}
    bad["sha256"] = fingerprint({k: v for k, v in bad.items() if k != "sha256"})
    with pytest.raises(ValueError, match="截止日之后"):
        run(bad, register(plan.model_copy(update={"tape_sha256": bad["sha256"]})))
    leaked = deepcopy(tape)
    leaked["data"]["announcements"] = [{"kind": "fixture"}]
    leaked["sha256"] = fingerprint({k: v for k, v in leaked.items() if k != "sha256"})
    with pytest.raises(ValueError, match="无公告和情绪"):
        run(leaked, register(plan.model_copy(update={"tape_sha256": leaked["sha256"]})))


def test_optional_statistics_require_complete_candidates_and_lock_the_windows():
    tape, plan = inputs()
    days = [value for value in tape["data"]["days"] if value >= plan.scope.start]
    payload = plan.model_dump(mode="json")
    payload["statistics"] = {
        "hypothesis": "检验候选在同池等权基准之上的超额",
        "failure_condition": "缺少完整基准或候选即不出统计结论",
        "comparison": "momentum_parameter_study", "benchmark": "same_pool_equal_weight",
        "candidates": ["reference", "short", "wide", "gate"],
        "folds": [{"train": {"start": days[0], "end": days[19]},
                   "validation": {"start": days[20], "end": days[79]}}],
        "block_sessions": 5, "bootstrap_draws": 199, "seed": 2048,
    }
    registered = ParameterPlan.model_validate(payload)
    first = run(tape, register(registered))["statistics"]
    assert first["status"] == "unqualified_search_history"
    assert first["observations"] == 60
    assert set(first["candidates"]) == set(payload["statistics"]["candidates"])
    falling_tape, _ = inputs(falling_index=True)
    blocked_register = registered.model_copy(update={"tape_sha256": falling_tape["sha256"]})
    assert run(falling_tape, register(blocked_register))["statistics"] == {
        "status": "unqualified_candidate", "candidates": {"gate": "diagnostic_only"}}
    payload["statistics"]["holdout"] = {"start": days[80], "end": days[90]}
    with pytest.raises(ValueError, match="正式留出隔离"):
        ParameterPlan.model_validate(payload)


def test_cli_registration_report_and_offline_verification(tmp_path, capsys):
    tape, plan = inputs()
    source, registration, report, frozen = (tmp_path / name for name in ("plan", "reg", "result", "tape"))
    source.write_text(plan.model_dump_json(), encoding="utf-8")
    frozen.write_text(json.dumps(tape), encoding="utf-8")
    assert main(["register", "--plan", str(source), "--registration", str(registration)]) == 0
    args = ["--registration", str(registration), "--tape", str(frozen), "--report", str(report)]
    assert main(["run", *args]) == 0
    assert main(["verify", *args]) == 0
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["status"] == "matched"
    with pytest.raises(SystemExit, match="1"):
        main(["run", *args])
    changed = json.loads(report.read_bytes())
    changed["outcomes"][0]["fills"] += 1
    report.write_text(json.dumps(changed), encoding="utf-8")
    assert main(["verify", *args]) == 1


def test_extract_uses_verified_workbench_archive_and_checks_end(tmp_path):
    tape, plan = inputs()
    folder = tmp_path / "archive"
    folder.mkdir()

    def make_archive(end):
        state = {"status": "completed", "id": "archive-id", "approved_at": "2025-01-01T10:00:00+08:00",
                 "approved_rules": {"top_n": 1}, "archive_required": True,
                 "request": {"comparison": "historical_momentum", "stocks": plan.scope.stocks,
                             "start": plan.scope.start, "end": end, "initial_cash": plan.scope.initial_cash}}
        report = {"engine": tape["engine"], "job_id": state["id"], "approved_at": state["approved_at"],
                  "plan": {"rules": state["approved_rules"]}, "coverage": tape["coverage"], "stock_pool": plan.scope.stocks,
                  "frozen_inputs": tape["data"], **{k: state["request"][k] for k in
                                                   ("start", "end", "comparison", "initial_cash")}}
        for name, payload in (("inputs", {"data": tape["data"], "coverage": tape["coverage"], "momentum_tape": tape}),
                              ("state", state), ("report", report)):
            (folder / f"{name}.json").write_text(json.dumps(payload), encoding="utf-8")
        (folder / "archive.json").unlink(missing_ok=True)
        save_receipt(folder, state, report)

    make_archive(plan.scope.end)
    target = tmp_path / "frozen.json"
    assert main(["extract", "--archive", str(folder), "--output", str(target)]) == 0
    assert json.loads(target.read_bytes()) == tape
    make_archive(tape["data"]["days"][-2])
    rejected = tmp_path / "rejected.json"
    with pytest.raises(SystemExit, match="1"):
        main(["extract", "--archive", str(folder), "--output", str(rejected)])
    assert not rejected.exists()
