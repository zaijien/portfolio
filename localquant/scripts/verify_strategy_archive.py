"""Check a research archive folder without opening the workbench or database."""

import argparse
import json
from pathlib import Path

from web.strategy_archive import verify_archive


def replay_market_report(report: dict) -> dict:
    from strategies.research_data import restore_inputs
    from strategies.return_attribution import performance_attribution
    from strategies.weekly_research import StrategyRules, run_weekly

    if report["engine"] != "localquant-weekly-v1" or report.get("comparison") != "market_only":
        raise ValueError("离线复算当前支持周度纯行情归档")
    expected = report["arms"]["market"]
    if expected["status"] != "complete":
        raise ValueError("归档中的行情组没有完成")
    data = restore_inputs(report["frozen_inputs"])
    actual = run_weekly(
        data, report["start"],
        StrategyRules.model_validate(report["plan"]["rules"]), "market", report["initial_cash"],
        positive_only=report["execution_parameters"]["positive_score_required"],
    )
    for section in ("decisions", "orders", "equity"):
        for number, (before, after) in enumerate(zip(expected[section], actual[section])):
            if before != after:
                return {"status": "failed", "section": section, "row": number + 1, "expected": before, "actual": after}
        if len(expected[section]) != len(actual[section]):
            return {"status": "failed", "section": section, "expected_count": len(expected[section]),
                    "actual_count": len(actual[section])}
    for section in ("metrics", "applied_signal_counts"):
        if expected[section] != actual[section]:
            return {"status": "failed", "section": section, "expected": expected[section], "actual": actual[section]}
    if "performance_attribution" in report:
        attribution = performance_attribution(data, report["start"], report["initial_cash"],
                                              {"market": {"status": "complete", **actual}},
                                              version=report["performance_attribution"].get("version", 1))
        if attribution != report["performance_attribution"]:
            return {"status": "failed", "section": "performance_attribution",
                    "expected": report["performance_attribution"], "actual": attribution}
    return {"status": "matched", "decisions": len(actual["decisions"]), "orders": len(actual["orders"]),
            "valuations": len(actual["equity"])}


def replay_report(folder: Path, report: dict, state: dict, *, original_version: bool = False) -> dict:
    if report.get("comparison") == "all_a_momentum":
        from strategies.all_a_benchmark import replay
        from strategies.momentum_validation import first_difference

        tape = json.loads((folder / "inputs.json").read_bytes())["all_a_tape"]
        actual = replay(tape)
        difference = first_difference(report["all_a_momentum"], actual)
        return ({"status": "failed", "first_difference": difference} if difference else
                {"status": "matched", "source_verification": "matched"})
    if report.get("comparison") != "historical_momentum":
        return replay_market_report(report)
    from strategies.momentum_experiment import ENGINE
    from strategies.momentum_validation import first_difference
    from strategies.replay_versions import engine_hint, run_original
    from web.strategy_jobs import ResearchJobs
    if report["engine"] != ENGINE:
        if original_version:
            # The archived v4 workbench has its own comparison entry point.
            script = """
import json, sys
from pathlib import Path
from web.strategy_jobs import ResearchJobs
from strategies.momentum_validation import first_difference
folder = Path(sys.argv[1])
read = lambda name: json.loads((folder / name).read_bytes())
state, inputs, report = read("state.json"), read("inputs.json"), read("report.json")
actual = ResearchJobs._compare_historical(inputs["momentum_tape"], state["request"], state["approved_rules"])
diff = first_difference(report["historical_momentum"], actual)
print(json.dumps({"status": "failed", "first_difference": diff} if diff else {"status": "matched"}, ensure_ascii=False))
"""
            inputs = json.loads((folder / "inputs.json").read_bytes())
            expected_sources = inputs["momentum_tape"].get("engine_sources")
            child = run_original(report["engine"], ["-c", script, str(folder.resolve())],
                                 expected_sources=expected_sources)
            if child.returncode:
                raise ValueError("原版本复算未完成：" + child.stderr.strip())
            result = json.loads(child.stdout)
            result["source_verification"] = "matched" if expected_sources else "legacy_source_hashes_missing"
            return result
        raise ValueError(engine_hint(report["engine"], ENGINE))
    inputs = json.loads((folder / "inputs.json").read_bytes())
    actual = ResearchJobs._compare_historical(inputs["momentum_tape"], state["request"], state["approved_rules"])
    difference = first_difference(report["historical_momentum"], actual)
    return ({"status": "failed", "first_difference": difference} if difference else
            {"status": "matched", "source_verification": "matched"})


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--replay", action="store_true", help="复算周度纯行情或历史动量归档")
    parser.add_argument("--portfolio", action="store_true", help="独立计算或核对统一组合报告")
    parser.add_argument("--original-version", action="store_true", help="使用登记的历史源代码版本隔离复算")
    args = parser.parse_args(argv)
    try:
        state = json.loads((args.folder / "state.json").read_bytes())
        if not isinstance(state, dict) or not isinstance(state.get("id"), str) or state.get("status") != "completed":
            raise ValueError("The task has no completed state")
        result = verify_archive(args.folder, state)
    except (OSError, TypeError, ValueError) as exc:
        result = {"status": "failed", "issues": [{"check": "state_invalid", "file": "state.json",
                                                  "detail": type(exc).__name__}]}
    if args.replay and result["status"] == "verified":
        try:
            result["replay"] = replay_report(args.folder, json.loads((args.folder / "report.json").read_bytes()), state,
                                             original_version=args.original_version)
        except (KeyError, OSError, TypeError, ValueError) as exc:
            result["replay"] = {"status": "failed", "reason": str(exc)}
        if result["replay"]["status"] != "matched":
            result["status"] = "failed"
    if args.portfolio and result["status"] in ("verified", "legacy"):
        from strategies.momentum_validation import first_difference
        from strategies.portfolio_report import build_portfolio_report

        try:
            report = json.loads((args.folder / "report.json").read_bytes())
            inputs = json.loads((args.folder / "inputs.json").read_bytes())
            actual = build_portfolio_report(report, inputs)
            expected = report.get("portfolio_report")
            difference = first_difference(expected, actual) if expected is not None else None
            result["portfolio"] = ({"status": "derived", "report": actual} if expected is None else
                                   {"status": "different", "first_difference": difference} if difference else
                                   {"status": "matched", "version": actual["version"]})
            if difference:
                result["status"] = "failed"
        except (ArithmeticError, KeyError, OSError, TypeError, ValueError) as exc:
            result.update(status="failed", portfolio={"status": "failed", "reason": str(exc)})
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return {"verified": 0, "legacy": 2, "failed": 1}[result["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
