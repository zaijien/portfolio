"""Register and capture point-in-time industry sentiment experiments."""

import argparse
import json
from pathlib import Path
import re

from agents.sentiment_agent import DailyInput, TURNOVER_SESSIONS, compute_groups
from agents.strategy_research import save_report
from main import ROOT
from store.timeutil import iso_ts, now
from strategies.sentiment_calendar import load_sentiment_calendar
from strategies.sentiment_study import ASSESSMENT, Baseline, StudyPlan, freeze, register

STORE = ROOT / "data" / "processed" / "sentiment"


def _read(path: Path):
    return json.loads(path.read_bytes())


def _protocol_path(fingerprint: str) -> Path:
    return STORE / "protocols" / f'{fingerprint}-{ASSESSMENT["version"]}.json'


def main(argv=None) -> int:
    cli = argparse.ArgumentParser(description="市场、行业和主题情绪")
    commands = cli.add_subparsers(dest="action", required=True)
    plan = commands.add_parser("register", help="预登记分组和参数")
    plan.add_argument("--plan", type=Path, required=True)
    score = commands.add_parser("score", help="计算单日截面，生成非前瞻预览")
    capture = commands.add_parser("capture", help="冻结对照决策")
    capture.add_argument("--protocol", type=Path, required=True)
    capture.add_argument("--baseline", type=Path, required=True)
    capture.add_argument("--preview", action="store_true", help="历史或合成输入预演，不计为前瞻")
    for command in (score, capture):
        command.add_argument("--daily", type=Path, required=True)
        command.add_argument("--history", type=Path, help="此前连续交易日截面的 JSON 数组")
    for command in (plan, score, capture):
        command.add_argument("--output", type=Path)
    args = cli.parse_args(argv)
    try:
        if args.action == "register":
            report = register(StudyPlan.model_validate(_read(args.plan)), registered_at=now())
            output = args.output or _protocol_path(report["plan_sha256"])
        else:
            today = DailyInput.model_validate(_read(args.daily))
            if args.history:
                history_rows = _read(args.history)
            elif args.action == "capture" and not args.preview:
                archived = sorted(path for path in (STORE / "daily").glob("????-??-??.json")
                                  if path.stem < today.trade_date.isoformat())
                history_rows = [_read(path) for path in archived[-TURNOVER_SESSIONS:]]
            else:
                history_rows = []
            history = [DailyInput.model_validate(row) for row in history_rows]
            if args.action == "score":
                report = {"schema_version": 1, "mode": "preview", "trade_date": today.trade_date.isoformat(),
                          "captured_at": iso_ts(now()), "groups": compute_groups(today, history)}
                output = args.output or STORE / "preview" / f'{report["trade_date"]}-score.json'
            else:
                protocol = _read(args.protocol)
                if not args.preview:
                    fingerprint = protocol["plan_sha256"]
                    if not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
                        raise ValueError("预登记指纹无效")
                    registered = _protocol_path(fingerprint)
                    if _read(registered) != protocol:
                        raise ValueError("请先使用 register 将计划登记到本机研究目录")
                report = freeze(
                    today, history, Baseline.model_validate(_read(args.baseline)), protocol,
                    captured_at=now(), prospective=not args.preview,
                    calendar_source=None if args.preview else load_sentiment_calendar(STORE),
                )
                output = args.output or STORE / report["mode"] / f'{report["trade_date"]}-{report["protocol"]["plan_sha256"][:12]}.json'
        save_report(output, report)
    except (KeyError, OSError, ValueError) as exc:
        cli.exit(1, f"情绪研究未完成：{exc}\n")
    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
