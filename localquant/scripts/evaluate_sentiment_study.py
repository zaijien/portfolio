"""Evaluate a frozen sector study, or preview it with the latest archived real panel."""

import argparse
from datetime import date, timedelta
import json
from pathlib import Path

from agents.sentiment_agent import CUTOFF_HOUR, TURNOVER_SESSIONS
from agents.strategy_research import save_report
from data_layer.sources.baostock_daily import daily_session
from main import db_file, load_settings
from scripts.collect_sentiment_data import daily_input
from scripts.sentiment_study import STORE
from store.timeutil import iso_ts, now, parse_ts
from strategies.research_data import _announcement_signals
from strategies.sentiment_calendar import load_sentiment_calendar
from strategies.sentiment_settlement import settle, settlement_window
from strategies.sentiment_study import ASSESSMENT, Baseline, StudyPlan, decision_digest, freeze, register
from strategies.weekly_research import FIRST_SIGNAL_LOOKBACK_DAYS, StrategyRules, signal_for, weekly_windows

BASELINE_LOOKBACK = 5
STOCKS_PER_GROUP = 10


def _read(path: Path):
    return json.loads(path.read_bytes())


def preview(source: Path, calendar, captured_at) -> tuple[dict, dict]:
    archived = _read(source / "inputs.json")
    outcomes = _read(source / "baostock-daily.json")
    bars = outcomes["rows"]
    days = sorted(bars["000001"])
    periods = [(i, next_i) for i, next_i in weekly_windows(days, days[0]).items()
               if i >= TURNOVER_SESSIONS and next_i + ASSESSMENT["holding_sessions"] <= len(days)]
    if not periods:
        raise ValueError("原始行情没有同时覆盖预热期和完整五日持有窗口")
    idx, following = periods[-1]
    day = days[idx]
    older = days[idx - BASELINE_LOOKBACK]
    group_rows = archived["sessions"][-1]["groups"]
    assignment = {}
    for group in group_rows:
        if group["kind"] == "market":
            continue
        selected = [code for code in sorted(group["codes"]) if code not in assignment][:STOCKS_PER_GROUP]
        if len(selected) < STOCKS_PER_GROUP:
            raise ValueError(f'{group["id"]} 候选股不足或与其他板块重叠')
        assignment.update(dict.fromkeys(selected, group["id"]))
    received = outcomes["received_at"]
    today = daily_input(bars, group_rows, day, received, session=False)
    history = [daily_input(bars, group_rows, previous, received, session=False)
               for previous in days[idx - TURNOVER_SESSIONS:idx]]
    cutoff = parse_ts(f"{day}T{CUTOFF_HOUR:02}:00:00+08:00")
    since = cutoff - timedelta(days=FIRST_SIGNAL_LOOKBACK_DAYS)
    records, evidence = _announcement_signals(db_file(load_settings()), list(assignment),
                                              since.date().isoformat(), day)
    signals = signal_for(records, cutoff, since, days[following])
    weight = StrategyRules().announcement_weight
    scores = {}
    for code in assignment:
        tape = bars[code]
        if any(date not in tape or tape[date]["tradestatus"] != "1" for date in (older, day)):
            raise ValueError(f"{code} 缺少基准评分需要的行情")
        scores[code] = float(tape[day]["close"]) / float(tape[older]["close"]) - 1
        if code in signals:
            scores[code] += weight * signals[code].score
    baseline = Baseline(available_at=iso_ts(cutoff), source="五日个股动量 + 按实际生成时间筛选的公告", scores=scores)
    protocol = register(StudyPlan(assignment=assignment, top_n=2), registered_at=captured_at)
    snapshot = freeze(today, history, baseline, protocol, captured_at=captured_at, prospective=False)
    report = settle(snapshot, outcomes, calendar, settled_at=captured_at)
    report["baseline_parameters"] = {
        "lookback_sessions": BASELINE_LOOKBACK, "announcement_weight": weight, "market_gate": False,
        "announcement_signal_ids": sorted(signal.id for signal in signals.values()), "announcement_coverage": evidence,
        "pool_selection": f"每板块按股票代码取前 {STOCKS_PER_GROUP} 只，按板块清单顺序去重",
    }
    report["source_archive"] = str(source)
    return snapshot, report


def fetch_outcomes(snapshot: dict, calendar) -> tuple[Path, dict]:
    if decision_digest(snapshot) != snapshot.get("decision_sha256"):
        raise ValueError("冻结决策指纹不一致")
    days = settlement_window(calendar, snapshot["trade_date"])
    settled_at = now()
    if settled_at.date().isoformat() <= days[-1] and (
        settled_at.date().isoformat() < days[-1] or settled_at.hour < 15
    ):
        raise ValueError("须等待完整持有窗口收盘")
    assigned = StudyPlan.model_validate(snapshot["protocol"]["plan"]).assignment
    codes = set().union(*(arm.get("selected", []) for arm in snapshot["arms"].values()))
    if not codes <= assigned.keys():
        raise ValueError("入选股票不属于预登记股票池")
    rows = {}
    with daily_session() as fetch:
        for code in ("000001", *sorted(codes)):
            result = fetch(code, date.fromisoformat(days[0]), date.fromisoformat(days[-1]))
            if len({row["date"] for row in result}) != len(result) or any(row["code"] != f"sh.{code}" for row in result):
                raise ValueError(f"{code} 结算行情代码或日期重复")
            rows[code] = {row["date"]: row for row in result}
    receipt = now()
    archive = STORE / "source" / f'outcomes-{receipt.strftime("%Y%m%dT%H%M%S%f")}.json'
    payload = {"source": "BaoStock daily", "received_at": iso_ts(receipt), "rows": rows}
    save_report(archive, payload)
    return archive, payload


def main(argv=None) -> int:
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest="action", required=True)
    demo = commands.add_parser("preview", help="用已保存的真实行情跑一次非前瞻对照")
    demo.add_argument("--source", type=Path)
    saved = commands.add_parser("settle", help="按固定窗口结算已冻结的前瞻记录")
    saved.add_argument("--snapshot", type=Path, required=True)
    saved.add_argument("--outcomes", type=Path, help="已归档行情；省略时从 BaoStock 取数")
    for command in (demo, saved):
        command.add_argument("--output", type=Path)
    args = cli.parse_args(argv)
    try:
        calendar = load_sentiment_calendar(STORE)
        captured = now()
        if args.action == "preview":
            source = args.source
            if source is None:
                latest = max((STORE / "preview").glob("*-real-*.json"), default=None)
                if latest is None:
                    raise ValueError("找不到真实行情存档，请先运行采集")
                source = Path(_read(latest)["source_archive"])
            snapshot, report = preview(source, calendar, captured)
        else:
            snapshot = _read(args.snapshot)
            if snapshot["mode"] != "prospective" or args.snapshot.resolve().parent != (STORE / "prospective").resolve():
                raise ValueError("请使用研究目录中已登记的前瞻快照")
            outcome_path, outcomes = ((args.outcomes, _read(args.outcomes))
                                      if args.outcomes else fetch_outcomes(snapshot, calendar))
            report = settle(snapshot, outcomes, calendar, settled_at=now())
            report["outcome_archive"] = str(outcome_path)
        tag = f'{report["trade_date"]}-{report["mode"]}-{report["decision_sha256"][:12]}'
        output = args.output or STORE / "evaluations" / f"{tag}.json"
        if args.action == "preview":
            save_report(output.with_name(f"{output.stem}.decision.json"), snapshot)
        save_report(output, report)
    except (KeyError, OSError, RuntimeError, ValueError) as exc:
        cli.exit(1, f"板块组合评估未完成：{exc}\n")
    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
