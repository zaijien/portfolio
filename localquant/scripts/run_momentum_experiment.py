"""Prepare, register, compare, and independently verify frozen momentum research."""

import argparse
import json
from pathlib import Path

from agents.strategy_research import save_report
from strategies.momentum_experiment import ENGINE, MomentumScope, compare_momentum, freeze_tape
from strategies.replay_versions import run_original
from strategies.momentum_validation import ValidationPlan, register, review_sealed, validate_momentum, verify_validation
from strategies.research_data import load_research_data
from strategies.research_quotes import read_cached_quotes


def read(path: Path) -> dict:
    return json.loads(path.read_bytes())


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    prepare = commands.add_parser("prepare")
    prepare.add_argument("--scope", required=True, type=Path)
    prepare.add_argument("--actions", required=True, type=Path)
    prepare.add_argument("--output", required=True, type=Path)
    prepare.add_argument("--history-db", type=Path, help="冻结历史股票池的证券资料库")
    prepare.add_argument("--lifecycle", type=Path, help="冻结经人工复核的退市和结算事件 JSON 列表")
    compare = commands.add_parser("compare")
    compare.add_argument("--scope", required=True, type=Path)
    compare.add_argument("--tape", required=True, type=Path)
    compare.add_argument("--output", required=True, type=Path)
    registration = commands.add_parser("register")
    registration.add_argument("--plan", required=True, type=Path)
    registration.add_argument("--tape", required=True, type=Path)
    registration.add_argument("--output", required=True, type=Path)
    run = commands.add_parser("run")
    run.add_argument("--registration", required=True, type=Path)
    run.add_argument("--tape", required=True, type=Path)
    verify = commands.add_parser("verify")
    verify.add_argument("--report", required=True, type=Path)
    verify.add_argument("--tape", required=True, type=Path)
    verify.add_argument("--original-version", action="store_true", help="隔离使用已登记的原始代码提交复算")
    review = commands.add_parser("review")
    review.add_argument("--report", required=True, type=Path)
    review.add_argument("--tape", required=True, type=Path)
    review.add_argument("--output", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        if getattr(args, "output", None) and args.output.exists():
            raise ValueError("输出已存在，请使用新文件名")
        if args.command == "prepare":
            scope = MomentumScope.model_validate(read(args.scope))
            action_bundle = read(args.actions)
            try:
                data, coverage = load_research_data(
                    Path("unused.db"), scope.stocks, scope.start, scope.end, None, weekly_warmup=120,
                    allow_missing_stocks=True, allow_missing_index=True, include_announcements=False,
                    prepare_quotes=read_cached_quotes,
                )
            except ValueError as exc:
                save_report(args.output, {"status": "data_blocked", "scope": scope.model_dump(mode="json"),
                                          "issues": [{"check": "calendar_or_scope_unusable", "reason": str(exc)}]})
                return 2
            coverage["requested_end"] = scope.end
            pool_bundle = None
            if args.history_db:
                from contextlib import closing
                from store.db import connect
                from strategies.historical_pool import freeze_pool
                with closing(connect(args.history_db, readonly=True)) as db:
                    pool_bundle = freeze_pool(db, data.days, scope.stocks)
            lifecycle = read(args.lifecycle) if args.lifecycle else None
            result = freeze_tape(data, coverage, "history", action_bundle=action_bundle,
                                 pool_bundle=pool_bundle, lifecycle=lifecycle)
        elif args.command == "compare":
            result = compare_momentum(read(args.tape), MomentumScope.model_validate(read(args.scope)))
        elif args.command == "register":
            result = register(ValidationPlan.model_validate(read(args.plan)), read(args.tape))
        elif args.command == "run":
            args.output = args.registration.with_suffix(".result.json")
            if args.output.exists():
                raise ValueError("已有封存或阻断回执，使用 verify 复核")
            result = validate_momentum(read(args.tape), read(args.registration))
        elif args.command == "verify":
            tape = read(args.tape)
            saved = read(args.report)
            if args.original_version and tape["engine"] != ENGINE:
                expected_sources = saved["receipt"]["engine_sources"]
                if not expected_sources:
                    raise ValueError("原始登记缺少源代码指纹")
                child = run_original(tape["engine"], ["-m", "scripts.run_momentum_experiment", "verify",
                                     "--tape", str(args.tape.resolve()), "--report", str(args.report.resolve())],
                                     expected_sources=expected_sources)
                print(child.stdout, end="")
                if child.stderr:
                    print(child.stderr, end="")
                return child.returncode
            result = verify_validation(tape, saved)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["status"] == "matched" else 1
        else:
            from main import _load_env, load_settings
            from models.deepseek import build_adapter
            result = review_sealed(read(args.report), read(args.tape),
                                   lambda: build_adapter(load_settings(), _load_env()))
        save_report(args.output, result)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
        parser.exit(1, f"{exc}\n")
    print(result.get("status", "saved"), args.output)
    return 2 if result.get("status") in ("data_blocked", "holdout_not_qualified") else 0


if __name__ == "__main__":
    raise SystemExit(main())
