"""Live-input registration, weekly decisions, and reproducible continuing shadow accounts."""

from datetime import date, datetime, timedelta
import json
from hashlib import sha256
from pathlib import Path

from pydantic import model_validator

from agents.sentiment_agent import Contract, DailyInput, TURNOVER_SESSIONS
from agents.strategy_research import save_report
from quant.sse_schedule import scheduled_after
from store.timeutil import FORWARD_CUTOFF, TZ, cutoff_on, iso_ts, parse_ts
from strategies.research_data import _announcement_signals
from strategies.sentiment_settlement import ARMS
from strategies.sentiment_study import ASSESSMENT, Baseline, StudyPlan, decision_digest, digest, freeze, register
from strategies.weekly_research import Bar, ReplayData, StrategyRules, execution_parameters, run_weekly, signal_for

VERSION = "continuous-sector-v2-sealed"
FROZEN_FILES = (
    "agents/sentiment_agent.py", "agents/strategy_research.py", "quant/market.py",
    "data_layer/sources/baostock_daily.py", "quant/rules_trading.py",
    "scripts/collect_sentiment_data.py", "scripts/run_sentiment_forward.py",
    "store/timeutil.py",
    "strategies/research_data.py", "strategies/sentiment_forward.py",
    "strategies/sentiment_study.py", "strategies/weekly_research.py",
)


class ForwardPlan(Contract):
    sector: StudyPlan
    baseline: StrategyRules
    end_on: str | None = None

    @model_validator(mode="after")
    def validate_pool(self):
        if self.sector.top_n != self.baseline.top_n or self.sector.top_n > len(self.sector.assignment):
            raise ValueError("三组目标持股数必须相同且不超过股票池")
        if self.sector.sentiment_weight != self.baseline.sentiment_weight:
            raise ValueError("情绪权重只使用同一个登记值")
        if any(len(code) != 6 or not code.isascii() or not code.isdigit() or
               not code.startswith(("60", "68")) or group not in ("000006", "930713")
               for code, group in self.sector.assignment.items()):
            raise ValueError("首批前瞻研究接受沪市 A 股，板块编号为 000006 或 930713")
        return self


def read_json(path: Path) -> dict:
    return json.loads(path.read_bytes())


def execution_revision() -> str:
    root = Path(__file__).parents[1]
    return digest({name: sha256((root / name).read_bytes().replace(b"\r\n", b"\n")).hexdigest()
                   for name in FROZEN_FILES})


def register_forward(root: Path, plan: ForwardPlan, registered_at) -> dict:
    if not plan.end_on:
        raise ValueError("请登记正式测试的结束日期")
    end = date.fromisoformat(plan.end_on)
    if end.isoformat() != plan.end_on or end <= registered_at.astimezone(TZ).date():
        raise ValueError("正式测试的结束日期须晚于登记日")
    roster_file = max((root / "preview").glob("*-real-*.json"), default=None)
    if roster_file is None:
        raise ValueError("先取得真实板块名单再登记")
    roster = read_json(roster_file)["memberships"]
    for code, group in plan.sector.assignment.items():
        if code not in roster[group]["latest"]["sse_a_codes"]:
            raise ValueError(f"{code} 不属于当前公开名单中的 {group}")
    config = plan.model_dump()
    revision = execution_revision()
    key = digest({"version": VERSION, "config": config, "execution_revision": revision})[:20]
    target = root / "forward" / key / "plan.json"
    if target.is_file():
        return read_json(target)
    record = {"id": key, "version": VERSION, "config": config, "execution_revision": revision,
              "registered_at": iso_ts(registered_at), "sector_protocol": register(plan.sector, registered_at=registered_at),
              "execution": {**execution_parameters(sorted(plan.sector.assignment)),
                            "decision_time": FORWARD_CUTOFF.isoformat(timespec="minutes")},
              "initial_cash": ASSESSMENT["initial_cash"]}
    record["plan_sha256"] = digest(record)
    try:
        save_report(target, record)
    except FileExistsError:
        return read_json(target)
    return record


def check_forward_plan(study: dict, revision: str) -> None:
    if study["plan_sha256"] != digest({key: val for key, val in study.items() if key != "plan_sha256"}):
        raise ValueError("登记参数指纹不一致")
    if study["execution_revision"] != revision:
        raise ValueError("执行代码与登记版本不一致，须恢复原版本后运行")


def timed_daily(root: Path, day: str) -> DailyInput | None:
    file = root / "daily" / f"{day}.json"
    if not file.is_file():
        return None
    value = DailyInput.model_validate(read_json(file))
    cutoff = cutoff_on(day, FORWARD_CUTOFF)
    if (value.membership_basis != "point_in_time" or value.trade_date.isoformat() != day or
            parse_ts(value.quote_observed_at) > cutoff or
            datetime.fromtimestamp(file.stat().st_mtime, TZ) > cutoff):
        raise ValueError(f"{day} 不是截止前留存的当日截面")
    return value


def _weekly_decision(root: Path, study: dict, day: str, following: str, source, db_path: Path, stamp) -> dict:
    plan = ForwardPlan.model_validate(study["config"])
    if not source.verified or not source.calendar.contains(day):
        raise ValueError("当日交易日历尚未核验")
    todays = timed_daily(root, day)
    reference_dates = [item for item in source.calendar.dates if item < day][-TURNOVER_SESSIONS:]
    history = [timed_daily(root, date) for date in reference_dates]
    if todays is None:
        raise ValueError("18:00 前缺少当日行情")
    if len(history) != TURNOVER_SESSIONS or any(row is None for row in history):
        raise ValueError(f"同口径实收预热截面不足，已有 {sum(row is not None for row in history)}/{TURNOVER_SESSIONS}")
    cutoff = cutoff_on(day, FORWARD_CUTOFF)
    if parse_ts(study["registered_at"]) >= parse_ts(todays.quote_observed_at):
        raise ValueError("批准计划晚于当日行情实收")
    since = cutoff - timedelta(days=7)
    signals, coverage = _announcement_signals(db_path, list(plan.sector.assignment), since.date().isoformat(), day)
    applicable = signal_for(signals, cutoff, since, following)
    prior = history[-plan.baseline.lookback]
    if todays.benchmark_close is None or prior.benchmark_close is None:
        raise ValueError("基准指数缺少评分所需的收盘价")
    scores = {}
    for code in plan.sector.assignment:
        current = todays.quotes.get(code)
        earlier = prior.quotes.get(code)
        if not current or not earlier or current.suspended or earlier.suspended or (
            current.close_price is None or earlier.close_price is None
        ):
            raise ValueError(f"{code} 缺少基准评分所需行情")
        scores[code] = current.close_price / earlier.close_price - 1
        if code in applicable:
            scores[code] += plan.baseline.announcement_weight * applicable[code].score
    off = plan.baseline.use_market_gate and todays.benchmark_close < prior.benchmark_close
    baseline = Baseline(available_at=iso_ts(cutoff), source="已审核的行情动量 + 按实际生成时间的公告",
                        scores=scores, risk_off=off)
    if not source.coverage.verified_version(reference_dates[0], day, source.version):
        raise ValueError("预热交易日历尚未全部核验")
    snapshot = freeze(todays, history, baseline, study["sector_protocol"],
                      captured_at=stamp, prospective=True, calendar_source=source, sealed_inputs=True)
    return {"status": "ready" if snapshot["status"] == "comparable" else "skipped",
            "date": day, "cutoff": iso_ts(cutoff), "planned_execution": following,
            "reason": None if snapshot["status"] == "comparable" else "至少一组缺少板块数据",
            "announcement_ids": sorted(record.id for record in applicable.values()),
            "announcement_coverage": coverage, "snapshot": snapshot}


def record_decision(root: Path, study: dict, day: str, source, db_path: Path, stamp) -> dict | None:
    cutoff = cutoff_on(day, FORWARD_CUTOFF)
    if stamp < cutoff:
        return None
    following = scheduled_after(date.fromisoformat(day))
    if not following or date.fromisoformat(following).isocalendar()[:2] == date.fromisoformat(day).isocalendar()[:2]:
        return None
    end_on = study["config"].get("end_on")
    if end_on and following > end_on:
        return None
    if parse_ts(study["registered_at"]) >= cutoff:
        return None
    location = root / "forward" / study["id"] / "decisions" / f"{day}.json"
    if location.is_file():
        return read_json(location)
    try:
        if stamp.date().isoformat() != day:
            raise ValueError("错过当周封存窗口")
        result = _weekly_decision(root, study, day, following, source, db_path, stamp)
    except ValueError as exc:
        result = {"status": "skipped", "date": day, "planned_execution": following, "reason": str(exc)}
    save_report(location, {**result, "recorded_at": iso_ts(stamp)})
    return result


def continuing_ledger(study: dict, decisions: list[dict], sessions: list[str],
                      observations: dict[str, DailyInput]) -> dict:
    plan = ForwardPlan.model_validate(study["config"])
    ready = [row for row in decisions if row["status"] == "ready"]
    if not ready:
        return {"status": "waiting", "eligible_weeks": 0, "changed_weeks": 0, "arms": {}}
    first = ready[0]["date"]
    days = [day for day in sessions if day >= first]
    missing = next((day for day in days if day not in observations), None)
    if missing:
        days = [day for day in days if day < missing]
    if len(days) < 2:
        return {"status": "waiting", "missing_session": missing, "eligible_weeks": 0, "changed_weeks": 0, "arms": {}}
    cash = study["initial_cash"]
    stocks = {code: {} for code in plan.sector.assignment}
    for day in days:
        for code, bars in stocks.items():
            quote = observations[day].quotes.get(code)
            if quote and not quote.suspended and quote.open_price is not None and quote.close_price is not None:
                bars[day] = Bar(quote.open_price, quote.close_price, quote.reference_close, quote.risk_warning)
    replay = ReplayData(days, stocks, {}, [], [])
    orders = {arm: {} for arm in ARMS}
    eligible_weeks = changed_weeks = 0
    last_day = date.fromisoformat(days[-1])
    next_session = scheduled_after(last_day)
    week_closed = (next_session is not None and
                   date.fromisoformat(next_session).isocalendar()[:2] != last_day.isocalendar()[:2])
    for row in ready:
        day = row["date"]
        if day not in days[:-1]:
            continue
        snapshot = row["snapshot"]
        if (snapshot["mode"] != "prospective" or decision_digest(snapshot) != snapshot["decision_sha256"]
                or digest(snapshot["inputs"]) != snapshot["inputs_sha256"]):
            raise ValueError(f"{day} 冻结快照指纹不一致")
        if days[days.index(day) + 1] != row["planned_execution"]:
            raise ValueError(f"{day} 计划开盘日与真实交易日历不一致")
        for arm, books in orders.items():
            books[day] = {"as_of": snapshot["captured_at"], "selected": snapshot["arms"][arm]["selected"]}
        if week_closed or any(day < item["date"] <= days[-1] for item in decisions):
            eligible_weeks += 1
            if set(orders["industry_sentiment"][day]["selected"]) != set(orders["industry_trend"][day]["selected"]):
                changed_weeks += 1
    arms = {}
    tentative = False
    for arm, books in orders.items():
        result = run_weekly(replay, days[1], plan.baseline, "market", cash, frozen_books=books)
        notional = sum(item["price"] * item["quantity"] for item in result["orders"] if item["status"] == "simulated_fill")
        result["metrics"]["turnover"] = notional / cash
        for mark in result["equity"]:
            quotes = observations[mark["date"]].quotes
            mark["uncertain_codes"] = [code for code in mark["stale_codes"]
                                       if code not in quotes or not quotes[code].suspended]
            tentative |= bool(mark["uncertain_codes"])
        arms[arm] = result
    return {"status": "provisional" if missing or tentative else "running",
            "through": days[-1], "missing_session": missing, "eligible_weeks": eligible_weeks,
            "changed_weeks": changed_weeks, "assessment_ready": not (missing or tentative) and
            eligible_weeks >= 12 and changed_weeks >= 6,
            "market_sha256": digest({day: observations[day].model_dump(mode="json") for day in days}),
            "arms": arms}


def seal_ready(ledger: dict) -> bool:
    return (ledger.get("status") == "running" and ledger.get("eligible_weeks", 0) > 0
            and all(ledger.get("arms", {}).get(arm, {}).get("equity") for arm in ARMS))
