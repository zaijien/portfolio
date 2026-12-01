"""Prepare, replay and independently verify the daily all-A benchmark."""

import argparse
import json
from pathlib import Path

from agents.strategy_research import save_report
from strategies.action_ledger import fingerprint
from strategies.all_a_adjudication import AllAStudyPlan, register_study, run_holdout, run_rolling
from strategies.all_a_benchmark import freeze, preflight, replay
from strategies.all_a_evidence import BenchmarkRequest, EvidenceSet
from strategies.all_a_import import complete_quotes, with_local_calendars
from strategies.all_a_validation import AllAValidationPlan, register, validate
from strategies.momentum_validation import first_difference
from strategies.trial_ledger import TrialLedger


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="command", required=True)
    actions.add_parser("schema", help="打印历史证据包 JSON Schema")
    actions.add_parser("study-schema", help="打印分离滚动期与最终留出的预登记计划 JSON Schema")
    for name in ("check", "prepare"):
        cmd = actions.add_parser(name)
        cmd.add_argument("--request", required=True, type=Path)
        cmd.add_argument("--evidence", required=True, type=Path)
        cmd.add_argument("--history-db", type=Path,
                         default=Path("data/processed/security_history/history.db"))
        if name == "prepare":
            cmd.add_argument("--output", required=True, type=Path)
            cmd.add_argument("--download", action="store_true", help="对登记的缺口允许在线补采")
    for name in ("run", "verify"):
        cmd = actions.add_parser(name)
        cmd.add_argument("--tape", required=True, type=Path)
        cmd.add_argument("--report", required=True, type=Path)
    for name in ("register-validation", "register-study"):
        registration = actions.add_parser(name)
        registration.add_argument("--tape", required=True, type=Path)
        registration.add_argument("--plan", required=True, type=Path)
        registration.add_argument("--registration", required=True, type=Path)
    for name in ("validate", "verify-validation"):
        cmd = actions.add_parser(name)
        cmd.add_argument("--tape", required=True, type=Path)
        cmd.add_argument("--registration", required=True, type=Path)
        cmd.add_argument("--report", required=True, type=Path)
    for name in ("judge-rolling", "verify-rolling", "judge-holdout", "verify-holdout"):
        cmd = actions.add_parser(name)
        cmd.add_argument("--tape", required=True, type=Path, help="滚动阶段冻结包")
        cmd.add_argument("--registration", required=True, type=Path)
        cmd.add_argument("--report", required=True, type=Path)
        if name.endswith("holdout"):
            cmd.add_argument("--holdout-tape", required=True, type=Path)
            cmd.add_argument("--rolling-report", required=True, type=Path)
        if name == "judge-holdout":
            cmd.add_argument("--trial-ledger", type=Path, help="工程测试可指定隔离数据库，正式裁决使用本机登记库")
    args = parser.parse_args(argv)

    try:
        if args.command in ("schema", "study-schema"):
            model = EvidenceSet if args.command == "schema" else AllAStudyPlan
            print(json.dumps(model.model_json_schema(), ensure_ascii=False, indent=2))
            return 0
        if args.command in ("check", "prepare"):
            scope = BenchmarkRequest.model_validate_json(args.request.read_bytes())
            evidence = with_local_calendars(EvidenceSet.model_validate_json(args.evidence.read_bytes()), scope)
            if args.command == "prepare" and args.output.exists():
                raise ValueError("冻结输出已存在，请使用新文件")
            evidence, preparation = complete_quotes(
                evidence, scope, args.history_db, download=getattr(args, "download", False))
            days, schedule, _, issues = preflight(evidence, scope)
            if args.command == "prepare":
                save_report(args.output, freeze(scope, evidence))
            print(json.dumps({"status": "data_blocked" if issues else "ready", "sessions": len(days),
                              "decisions": len(schedule), "issues": preparation + issues},
                             ensure_ascii=False, indent=2))
            return 2 if issues else 0

        tape = json.loads(args.tape.read_bytes())
        if args.command == "register-study":
            plan = AllAStudyPlan.model_validate_json(args.plan.read_bytes())
            save_report(args.registration, register_study(tape, plan))
            return 0
        if args.command in ("judge-rolling", "verify-rolling", "judge-holdout", "verify-holdout"):
            if args.command.startswith("judge-") and args.report.exists():
                raise ValueError("裁决报告已存在，请使用原报告进行复算")
            receipt = json.loads(args.registration.read_bytes())
            if args.command.endswith("holdout"):
                ledger = None
                if args.command == "judge-holdout":
                    if receipt["plan"]["purpose"] == "formal":
                        ledger = TrialLedger(Path(__file__).resolve().parents[1] / "data/processed/research_trials/trials.db")
                    elif args.trial_ledger:
                        ledger = TrialLedger(args.trial_ledger)

                def load_holdout():
                    if not args.holdout_tape.is_file():
                        raise FileNotFoundError(args.holdout_tape)
                    if ledger:
                        ledger.mark_holdout(receipt["plan"]["holdout_tape_sha256"], receipt["sha256"], "opening")
                    holdout = json.loads(args.holdout_tape.read_bytes())
                    if ledger and holdout.get("sha256") == receipt["plan"]["holdout_tape_sha256"]:
                        ledger.mark_holdout(holdout["sha256"], receipt["sha256"], "read",
                                            fingerprint({"evidence": holdout["evidence"], "period": receipt["plan"]["holdout"]}))
                    return holdout

                result = run_holdout(tape, receipt, json.loads(args.rolling_report.read_bytes()),
                                     load_holdout)
            else:
                result = run_rolling(tape, receipt)
            if args.command.startswith("judge-"):
                save_report(args.report, result)
                if args.command == "judge-holdout" and ledger:
                    ledger.mark_holdout(result["holdout_tape_sha256"], receipt["sha256"], "published")
                print(result["status"])
                return 0 if result["status"] == "passed" else 2
            return _compare_report(args.report, result)
        if args.command == "register-validation":
            plan = AllAValidationPlan.model_validate_json(args.plan.read_bytes())
            save_report(args.registration, register(tape, plan))
            return 0
        if args.command in ("validate", "verify-validation"):
            result = validate(tape, json.loads(args.registration.read_bytes()))
        else:
            result = replay(tape)
        if args.command == "run":
            save_report(args.report, result)
            print(result["status"])
            return 0 if result["status"] == "complete" else 2
        if args.command == "validate":
            save_report(args.report, result)
            print(result["status"])
            return 0 if result["status"] == "sealed" else 2
        return _compare_report(args.report, result)
    except (OSError, TypeError, ValueError, KeyError, RuntimeError) as error:
        parser.exit(1, f"{error}\n")


def _compare_report(path: Path, result: dict) -> int:
    difference = first_difference(json.loads(path.read_bytes()), result)
    print(json.dumps({"status": "different", "first_difference": difference} if difference else
                     {"status": "matched"}, ensure_ascii=False, indent=2))
    return 1 if difference else 0


if __name__ == "__main__":
    raise SystemExit(main())
