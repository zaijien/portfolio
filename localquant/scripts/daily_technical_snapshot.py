"""Capture or verify a daily technical snapshot using local inputs only."""

import argparse
import json
from pathlib import Path

from agents.strategy_research import save_report
from quant.daily_snapshot import capture, verify


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="command", required=True)
    capture_command = actions.add_parser("capture")
    capture_command.add_argument("--stock", required=True)
    capture_command.add_argument("--start", required=True)
    capture_command.add_argument("--as-of", required=True)
    capture_command.add_argument("--output", required=True, type=Path)
    verification = actions.add_parser("verify")
    verification.add_argument("--snapshot", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "verify":
            snapshot = json.loads(args.snapshot.read_bytes())
            verify(snapshot)
            result = {"status": "matched", "sha256": snapshot["sha256"]}
        else:
            snapshot = capture(args.stock, args.start, args.as_of)
            save_report(args.output, snapshot)
            result = {"status": "saved", "sha256": snapshot["sha256"],
                      "series": {key: value["status"] for key, value in snapshot["result"]["series"].items()}}
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (OSError, TypeError, KeyError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
