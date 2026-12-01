"""Register, run or verify an engineering momentum parameter study."""

import argparse
import json
from pathlib import Path

from agents.strategy_research import save_report
from strategies.action_ledger import fingerprint
from strategies.momentum_experiment import ENGINE
from strategies.momentum_parameter_study import ParameterPlan, _check_input_end, register, run
from strategies.momentum_validation import first_difference
from strategies.replay_versions import engine_sources
from web.strategy_archive import verify_archive


def _archive_inputs(folder: Path) -> dict:
    state = json.loads((folder / "state.json").read_bytes())
    if state["status"] != "completed" or state["request"]["comparison"] != "historical_momentum":
        raise ValueError("须提供已完成的历史动量任务目录")
    if verify_archive(folder, state)["status"] != "verified":
        raise ValueError("研究归档未通过完整性校验")
    frozen = json.loads((folder / "inputs.json").read_bytes())
    tape = frozen["momentum_tape"]
    if tape["engine"] != ENGINE or tape["engine_sources"] != engine_sources():
        raise ValueError("归档使用其他版本的历史动量引擎")
    if (tape["data"] != frozen["data"] or
            tape["sha256"] != fingerprint({key: value for key, value in tape.items() if key != "sha256"})):
        raise ValueError("归档内的冻结资料指纹不符")
    _check_input_end(tape, state["request"]["end"])
    return tape


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("schema")
    extract = commands.add_parser("extract")
    extract.add_argument("--archive", type=Path, required=True)
    extract.add_argument("--output", type=Path, required=True)
    registration = commands.add_parser("register")
    registration.add_argument("--plan", type=Path, required=True)
    registration.add_argument("--registration", type=Path, required=True)
    for name in ("run", "verify"):
        command = commands.add_parser(name)
        for field in ("tape", "registration", "report"):
            command.add_argument(f"--{field}", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "schema":
            print(json.dumps(ParameterPlan.model_json_schema(), ensure_ascii=False, indent=2))
            return 0
        if args.command == "extract":
            tape = _archive_inputs(args.archive)
            save_report(args.output, tape)
            print(json.dumps({"tape_sha256": tape["sha256"], "provenance": tape["provenance"]}))
            return 0
        if args.command == "register":
            plan = ParameterPlan.model_validate_json(args.plan.read_bytes())
            save_report(args.registration, register(plan))
            return 0
        result = run(json.loads(args.tape.read_bytes()), json.loads(args.registration.read_bytes()))
        if args.command == "run":
            save_report(args.report, result)
            print(result["status"])
            return 0 if result["status"] == "complete" else 2
        difference = first_difference(json.loads(args.report.read_bytes()), result)
        print(json.dumps({"status": "different", "first_difference": difference} if difference
                         else {"status": "matched"}, ensure_ascii=False))
        return 1 if difference else 0
    except (OSError, TypeError, ValueError, KeyError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
