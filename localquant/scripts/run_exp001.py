"""Freeze, preflight and reproduce the fixed EXP-001 research matrix."""

import argparse
import json
from pathlib import Path

from agents.strategy_research import save_report
from strategies.all_a_evidence import EvidenceSet
from strategies.exp001 import MarketBenchmark, Plan, freeze, replay
from strategies.momentum_validation import first_difference


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="command", required=True)
    actions.add_parser("schema")
    prepare = actions.add_parser("freeze")
    for name in ("plan", "evidence", "benchmark", "output"):
        prepare.add_argument(f"--{name}", type=Path, required=True)
    for name in ("check", "run", "verify"):
        command = actions.add_parser(name)
        command.add_argument("--tape", type=Path, required=True)
        if name != "check":
            command.add_argument("--report", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "schema":
            print(json.dumps({key: model.model_json_schema() for key, model in (
                ("plan", Plan), ("evidence", EvidenceSet), ("benchmark", MarketBenchmark))},
                ensure_ascii=False, indent=2))
            return 0
        if args.command == "freeze":
            payload = freeze(Plan.model_validate_json(args.plan.read_bytes()),
                             EvidenceSet.model_validate_json(args.evidence.read_bytes()),
                             MarketBenchmark.model_validate_json(args.benchmark.read_bytes()))
            save_report(args.output, payload)
            return 0
        if args.command == "run" and args.report.exists():
            raise ValueError("报告已存在，请使用 verify 复算")
        result = replay(json.loads(args.tape.read_bytes()), check_only=args.command == "check")
        if args.command == "verify":
            difference = first_difference(json.loads(args.report.read_bytes()), result)
            print(json.dumps({"status": "different", "first_difference": difference} if difference
                             else {"status": "matched"}, ensure_ascii=False))
            return 1 if difference else 0
        if args.command == "run":
            save_report(args.report, result)
        print(json.dumps({key: result[key] for key in ("status", "evaluation_sessions", "schedule_counts", "issues")},
                         ensure_ascii=False, indent=2))
        return 0 if result["status"] in ("ready", "complete") else 2
    except (OSError, ValueError, TypeError, KeyError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
