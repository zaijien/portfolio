"""Local workbench jobs with frozen inputs and an explicit approval step."""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import date
from hashlib import sha256
from pathlib import Path
from threading import RLock
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from agents.strategy_research import ResearchPlan, propose_plan, research, save_report
from data_layer.http import PoliteClient
from main import _load_env, load_settings
from models.deepseek import ModelCallError, build_adapter
from quant.calendar_source import SSE, load_calendar_source, market_of
from quant.coverage import VERIFIED
from store.db import connect
from store.timeutil import iso_ts, now
from strategies.research_data import freeze_inputs, load_research_data, restore_inputs
from strategies.research_archive import archive_announcements, discover_announcements, download_original
from strategies.research_quotes import prepare_historical_quotes, prepare_quotes, read_cached_quotes
from strategies.research_sentiment import dataset_path, list_datasets, select_sentiment
from strategies.research_qualification import ValidationMode, require_signal_qualification
from strategies.historical_pool import freeze_pool
from strategies.momentum_experiment import MomentumScope, compare_momentum, freeze_tape
from strategies.all_a_benchmark import freeze as freeze_all_a, preflight as preflight_all_a, replay as replay_all_a
from strategies.all_a_evidence import DECISION_CUTOFF_PATTERN, LOOKBACK, REBALANCE, BenchmarkRequest, EvidenceSet
from strategies.all_a_coverage import market_coverage
from strategies.portfolio_report import build_portfolio_report
from strategies.trial_ledger import TrialLedger
from strategies.action_ledger import fingerprint
from strategies.all_a_import import complete_quotes, with_local_calendars
from strategies.security_history import capture_roster, identity_record, lifecycle_for, roster_at, save_evidence, versions
from store.db import apply_migrations
from strategies.boll_research import BollRules, boll_execution, run_boll
from strategies.sma_research import SMARules, run_sma, sma_execution
from strategies.weekly_research import ANNOUNCEMENT_MODES, Comparison, StrategyRules, execution_parameters, weekly_windows
from web.strategy_archive import RECEIPT_VERSION, save_receipt, verify_archive, write_bundle

JOB_ID = re.compile(r"[0-9a-f]{32}")
DAILY_STRATEGIES = {
    "sma_cross": (SMARules, sma_execution, run_sma, "验证日线双均线交叉规则", "localquant-sma-v1", "sma"),
    "boll_bands": (BollRules, boll_execution, run_boll, "验证日线布林带均值回归规则", "localquant-boll-v1", "boll"),
}
HISTORICAL_MOMENTUM = "historical_momentum"
ALL_A_MOMENTUM = "all_a_momentum"


class HistoricalRules(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    top_n: int = Field(default=1, ge=1, le=5)
    use_market_gate: bool = False
    minimum_listing_days: int = Field(default=0, ge=0, le=3650)
    exclude_st: bool = False
    board_filter: Literal["all", "main", "star"] = "all"
    tax_policy: Literal["gross", "individual_cash_dividend"] = "individual_cash_dividend"


class AllARules(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    exclude_st: bool


class ResearchScope(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    stocks: list[str] = Field(default_factory=list, max_length=30)
    start: str
    end: str
    comparison: Comparison | Literal["sma_cross", "boll_bands", "historical_momentum", "all_a_momentum"] = "standard"


class ResearchRequest(ResearchScope):
    goal: str = Field(default="", max_length=2000)
    failure_condition: str = Field(default="", max_length=2000)
    initial_cash: float = Field(default=100_000, ge=1000, le=100_000_000)
    parent_id: str | None = None
    announcement_mode: Literal["recorded_in_time", "historically_reconstructed"] = "recorded_in_time"
    sentiment_dataset: str | None = None
    validation_mode: ValidationMode = "exploratory"
    action_dataset: str | None = None
    all_a_dataset: str | None = None
    all_a_exclude_st: bool = True
    all_a_decision_cutoff: str = Field(default="15:00", pattern=DECISION_CUTOFF_PATTERN)


def check_quote_coverage(scope: ResearchScope, database: Path) -> dict:
    if not scope.stocks or scope.comparison == ALL_A_MOMENTUM:
        raise ValueError("固定股票范围的行情检查需要股票代码")
    daily = scope.comparison in DAILY_STRATEGIES
    if daily and len(scope.stocks) != 1:
        raise ValueError("日线策略当前只接受一只沪市股票")
    data, coverage = load_research_data(
        database, scope.stocks, scope.start, scope.end, None,
        allow_missing_stocks=True, allow_missing_index=True,
        prepare_quotes=read_cached_quotes, include_announcements=False, require_weekly=not daily,
        weekly_warmup=120 if scope.comparison == HISTORICAL_MOMENTUM else 20,
    )

    def summarize(bars: dict, info: dict) -> dict:
        return {
            "available": len(bars),
            "available_in_range": sum(day >= scope.start for day in bars),
            "missing_dates": info["missing_dates"],
            "conflict_dates": info.get("conflict_dates", []),
            "confirmed_suspensions": info.get("confirmed_suspensions", []),
        }

    market = None if daily else summarize(data.index, coverage["market"])
    stocks = {code: summarize(bars, coverage["stocks"][code]) for code, bars in data.stocks.items()}
    blocked = (market is not None and bool(market["missing_dates"])) or not any(
        item["available_in_range"] for item in stocks.values()
    )
    rows = list(stocks.values()) + ([market] if market is not None else [])
    status = "blocked" if blocked else "partial" if any(row["missing_dates"] for row in rows) else "ready"
    return {
        "status": status, "calendar_version": coverage["calendar_version"],
        "research_sessions": sum(day >= scope.start for day in data.days),
        "warmup_sessions": sum(day < scope.start for day in data.days),
        "market": market, "stocks": stocks,
    }


def research_dates() -> dict:
    source = load_calendar_source(SSE)
    if not source.verified:
        return {}
    for span in sorted(source.coverage.spans, key=lambda span: span.end, reverse=True):
        if span.status != VERIFIED:
            continue
        days = [day for day in source.calendar.dates if span.start <= day <= span.end]
        if len(days) > 20 and len(weekly_windows(days, days[20])) >= 2:
            return {"start": days[20], "end": span.end}
    return {}


class JobConflict(ValueError):
    pass


def _trial_outcomes(report: dict) -> dict:
    arms = report.get("portfolio_report", {}).get("arms", {})
    return ({arm: row["status"] for arm, row in arms.items()} or
            {"run": report.get("all_a_momentum", report.get("historical_momentum", {})).get("status", "no_equity")})


def public_job(job: dict) -> dict:
    if job["status"] == "completed":
        return job
    public = {key: value for key, value in job.items() if key not in ("evidence", "coverage")}
    if job["request"].get("comparison") == ALL_A_MOMENTUM and "coverage" in job:
        coverage = job["coverage"]
        public["coverage"] = {**coverage, "issues": coverage.get("issues", [])[:30]}
    elif "coverage" in job:
        public["coverage"] = {"calendar_version": job["coverage"].get("calendar_version")}
    return public


class ResearchJobs:
    def __init__(self, root: Path, db: Path, *, adapter_factory=None):
        self.root = root
        self.db = db
        self.trials = TrialLedger(root.parent / "research_trials" / "trials.db")
        self.adapter_factory = adapter_factory or (lambda: build_adapter(load_settings(), _load_env()))
        self.lock = RLock()
        self.workers = ThreadPoolExecutor(max_workers=2, thread_name_prefix="strategy")
        for job in self.list():
            self.trials.record(job)
            if job["status"] in ("preparing", "queued", "running", "reviewing"):
                path = self._path(job["id"], "report.json")
                if path.is_file() and (not job.get("archive_required")
                                       or verify_archive(path.parent, job)["status"] == "verified"):
                    fields = ({"trial_outcomes": _trial_outcomes(json.loads(path.read_bytes()))}
                              if "experiment_id" in job else {})
                    self._update(job["id"], status="completed", stage=None, **fields)
                else:
                    self._update(job["id"], status="interrupted", stage=None,
                                 error="工作台重启，任务已中断。可以复制参数后重新提交。")

    def _path(self, job_id: str, name: str) -> Path:
        if not JOB_ID.fullmatch(job_id):
            raise FileNotFoundError
        return self.root / job_id / name

    def get(self, job_id: str) -> dict:
        with self.lock:
            return json.loads(self._path(job_id, "state.json").read_bytes())

    def list(self) -> list[dict]:
        with self.lock:
            ids = [path.parent.name for path in self.root.glob("*/state.json")
                   if JOB_ID.fullmatch(path.parent.name)]
            return sorted((self.get(job_id) for job_id in ids),
                          key=lambda job: (job["created_at"], job["id"]), reverse=True)

    def _write(self, job: dict) -> None:
        path = self._path(job["id"], "state.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as handle:
            temporary = Path(handle.name)
            try:
                json.dump(job, handle, ensure_ascii=False, allow_nan=False)
                handle.close()
                os.replace(temporary, path)
            finally:
                handle.close()
                temporary.unlink(missing_ok=True)
        self.trials.record(job)

    def _update(self, job_id: str, **fields) -> dict:
        with self.lock:
            job = {**self.get(job_id), **fields, "updated_at": iso_ts(now())}
            self._write(job)
            return job

    def create(self, request: ResearchRequest) -> dict:
        codes = request.stocks
        all_a = request.comparison == ALL_A_MOMENTUM
        if all_a:
            if codes or request.sentiment_dataset or request.action_dataset or request.all_a_dataset not in self.all_a_datasets():
                raise ValueError("全 A 动量使用已登记的三市历史证据包，股票名单由历史资料确定")
        elif not codes or request.all_a_dataset:
            raise ValueError("请输入研究股票代码")
        if (request.validation_mode == "strict" and request.comparison in ANNOUNCEMENT_MODES
                and request.announcement_mode == "historically_reconstructed"):
            raise ValueError("事后重建公告只可用于探索性回测")
        if len(set(codes)) != len(codes) or any(
            not re.fullmatch(r"[0-9]{6}", code) or market_of(code) != SSE for code in codes
        ):
            raise ValueError("请输入不重复的上交所六位股票代码")
        if (date.fromisoformat(request.start).isoformat() != request.start
                or date.fromisoformat(request.end).isoformat() != request.end
                or request.start >= request.end):
            raise ValueError("请输入有效的起止日期")
        if request.comparison in ("sentiment_only", "all_signals") and not request.sentiment_dataset:
            raise ValueError("情绪对照需要选择一个已登记的情绪数据集")
        if request.comparison in ("market_only", "announcement_only") and request.sentiment_dataset:
            raise ValueError("所选研究模式不使用情绪数据集")
        if request.comparison in DAILY_STRATEGIES and (len(codes) != 1 or request.sentiment_dataset):
            raise ValueError("日线策略当前只接受一只沪市股票，使用日线行情")
        if request.comparison == HISTORICAL_MOMENTUM:
            if len(codes) < 2 or request.sentiment_dataset:
                raise ValueError("历史动量对照需要至少两只沪股，仅使用行情")
            if request.action_dataset and request.action_dataset not in self.action_datasets():
                raise ValueError("找不到登记的公司行为证据")
        if request.sentiment_dataset and not dataset_path(self.sentiment_directory, request.sentiment_dataset).is_file():
            raise ValueError("找不到选择的情绪数据集")
        timestamp = iso_ts(now())
        request_record = request.model_dump()
        if not all_a:
            request_record.pop("all_a_dataset")
            request_record.pop("all_a_exclude_st")
            request_record.pop("all_a_decision_cutoff")
        job = {"id": uuid4().hex, "request": request_record, "status": "preparing",
               "stage": "data", "created_at": timestamp, "updated_at": timestamp, "archive_required": True}
        job["experiment_id"] = job["id"]
        with self.lock:
            if request.parent_id is not None:
                parent = self.get(request.parent_id)
                if parent["request"].get("comparison", "standard") == request.comparison:
                    job["copied_rules"] = parent.get("approved_rules")
                    job["experiment_id"] = parent.get("experiment_id", parent["id"])
            if sum(row["status"] in ("preparing", "queued", "running", "reviewing") for row in self.list()) >= 8:
                raise JobConflict("正在处理的任务较多，请等现有任务完成")
            self._write(job)
            self.workers.submit(self._prepare, job["id"], request)
        return job

    def create_exp001_preflight(self) -> dict:
        from web.exp001_preflight import END, START

        stamp = iso_ts(now())
        job_id = uuid4().hex
        job = {"id": job_id, "experiment_id": job_id, "status": "preparing", "stage": "exp001_preflight",
               "created_at": stamp, "updated_at": stamp,
               "request": {"comparison": "exp001_preflight", "start": START, "end": END, "stocks": [],
                           "goal": "横截面动量与参数敏感性 · 七组真实资料预检", "initial_cash": None}}
        with self.lock:
            if sum(row["status"] in ("preparing", "queued", "running", "reviewing") for row in self.list()) >= 8:
                raise JobConflict("正在处理的任务较多，请等现有任务完成")
            self._write(job)
            self.workers.submit(self._run_exp001_preflight, job_id)
        return job

    def _run_exp001_preflight(self, job_id: str) -> None:
        from web.exp001_preflight import inspect

        try:
            details = inspect()
            output = self._path(job_id, "exp001-preflight.json")
            save_report(output, details)
            self._update(job_id, status="data_blocked", stage=None,
                         preflight_sha256=sha256(output.read_bytes()).hexdigest(),
                         stages=[{"stage": "exp001_preflight", "at": iso_ts(now())}])
        except Exception as exc:
            self._fail(job_id, exc)

    def exp001_preflight(self, job_id: str) -> dict:
        job = self.get(job_id)
        if job["request"]["comparison"] != "exp001_preflight" or job["status"] != "data_blocked":
            raise FileNotFoundError
        raw = self._path(job_id, "exp001-preflight.json").read_bytes()
        if sha256(raw).hexdigest() != job["preflight_sha256"]:
            raise JobConflict("EXP-001 预检文件指纹不符")
        return json.loads(raw)

    @property
    def sentiment_directory(self) -> Path:
        return self.root.parent / "strategy_sentiment"

    @property
    def all_a_directory(self) -> Path:
        return self.root.parent / "all_a_evidence"

    def all_a_datasets(self) -> list[str]:
        return sorted(path.stem for path in self.all_a_directory.glob("*.json")
                      if path.is_file() and re.fullmatch(r"[A-Za-z0-9_-]{1,80}", path.stem))

    def _read_all_a(self, request: ResearchRequest) -> tuple[BenchmarkRequest, EvidenceSet]:
        if request.all_a_dataset not in self.all_a_datasets():
            raise ValueError("缺少已登记的三市历史证据包")
        path = self.all_a_directory / f"{request.all_a_dataset}.json"
        evidence = EvidenceSet.model_validate_json(path.read_bytes())
        scope = BenchmarkRequest(start=request.start, end=request.end, initial_cash=request.initial_cash,
                                 exclude_st=request.all_a_exclude_st, decision_cutoff=request.all_a_decision_cutoff)
        return scope, with_local_calendars(evidence, scope)

    def all_a_coverage(self, request: ResearchRequest) -> dict:
        scope, evidence = self._read_all_a(request)
        evidence, preparation = complete_quotes(evidence, scope, self.history_database, download=False)
        coverage = self._all_a_checks(scope, evidence, preparation)
        return {**coverage, "issues": coverage["issues"][:30]}

    @staticmethod
    def _all_a_checks(scope: BenchmarkRequest, evidence: EvidenceSet, preparation: list) -> dict:
        days, decisions, _, issues = preflight_all_a(evidence, scope)
        combined = issues + preparation
        return {"status": "blocked" if issues else "ready", "sessions": len(days),
                "decisions": len(decisions), "issues": combined, "scope": evidence.scope,
                "markets": market_coverage(evidence, scope),
                "issue_counts": dict(Counter(item["check"] for item in combined))}

    def _prepare_all_a(self, job_id: str, request: ResearchRequest) -> None:
        stages = []

        def progress(stage: str) -> None:
            stages.append({"stage": stage, "at": iso_ts(now())})
            self._update(job_id, stage=stage, stages=stages)

        progress("all_a_read")
        scope, evidence = self._read_all_a(request)
        evidence, preparation = complete_quotes(evidence, scope, self.history_database, download=True,
                                                progress=lambda market: progress(f"all_a_quotes_{market}"))
        progress("all_a_check")
        coverage = self._all_a_checks(scope, evidence, preparation)
        progress("all_a_freeze")
        tape = freeze_all_a(scope, evidence)
        coverage["frozen"] = {"sha256": tape["sha256"], "engine": tape["engine"]}
        input_path = self._path(job_id, "inputs.json")
        save_report(input_path, {"all_a_tape": tape, "coverage": coverage})
        plan = {"hypothesis": f"{LOOKBACK} 个交易日动量，合格证券前 20%，每 {REBALANCE} 个交易日等权调仓",
                "rules": {"exclude_st": scope.exclude_st}}
        self._update(job_id, status="awaiting_approval", stage=None, proposed_plan=plan,
                     coverage={**coverage, "issues": coverage["issues"][:30]},
                     inputs_file_sha256=sha256(input_path.read_bytes()).hexdigest(),
                     execution={"tax_policy": "gross", "buy_and_sell": "next_open"})

    def sentiment_datasets(self) -> list[dict]:
        return list_datasets(self.sentiment_directory)

    @property
    def history_database(self) -> Path:
        return self.root.parent / "security_history" / "history.db"

    @property
    def action_directory(self) -> Path:
        return self.root.parent.parent / "raw" / "corporate_actions"

    def action_datasets(self) -> list[str]:
        from strategies.action_ledger import fingerprint
        names = []
        for path in self.action_directory.glob("*.json"):
            if path.is_symlink() or not re.fullmatch(r"[A-Za-z0-9_.-]+\.json", path.name):
                continue
            try:
                bundle = json.loads(path.read_bytes())
                if (isinstance(bundle, dict) and bundle.get("schema_version") == 1
                        and {"start", "end", "stocks"} <= bundle.keys()
                        and bundle.get("sha256") == fingerprint({k: v for k, v in bundle.items() if k != "sha256"})):
                    names.append(path.name)
            except (OSError, ValueError):
                continue
        return sorted(names)

    def _historical_tape(self, request: ResearchRequest, data, coverage, job_id: str) -> dict:
        from data_layer.sources.baostock_history import history_session
        coverage["requested_end"] = request.end
        with closing(connect(self.history_database)) as db:
            apply_migrations(db)
            required_dates = [data.days[index - 1] for index, day in enumerate(data.days)
                              if index and day >= request.start]
            missing = [day for day in required_dates if roster_at(db, day)["status"] == "missing"]
            missing_identity = [code for code in request.stocks if not versions(db, "security_basic", "sh." + code)]
            if missing or missing_identity:
                self._update(job_id, stage="historical_roster")
                try:
                    with history_session() as (fetch, identity):
                        for day in missing:
                            capture_roster(db, day, fetch)
                        for code in missing_identity:
                            symbol = "sh." + code
                            save_evidence(db, identity_record(symbol, identity(symbol), iso_ts(now())))
                except (OSError, ValueError, RuntimeError) as exc:
                    coverage["roster_download_error"] = str(exc)
            pool = freeze_pool(db, data.days, request.stocks)
            lifecycle = lifecycle_for(db, request.stocks)
        actions = (json.loads((self.action_directory / request.action_dataset).read_bytes())
                   if request.action_dataset else None)
        return freeze_tape(data, coverage, "history", action_bundle=actions, pool_bundle=pool, lifecycle=lifecycle)

    @staticmethod
    def _compare_historical(tape: dict, request: dict, approved_rules: dict) -> dict:
        rules = HistoricalRules.model_validate(approved_rules)
        scope = MomentumScope(stocks=request["stocks"], start=request["start"], end=request["end"],
                              initial_cash=request["initial_cash"], **rules.model_dump())
        return compare_momentum(tape, scope, require_reviewed_pool=request.get("validation_mode") == "strict")

    def _evidence(self, request: ResearchRequest) -> dict:
        with closing(connect(self.db, readonly=True)) as db:
            return {code: [dict(row) for row in db.execute("""
                SELECT e.event_id, e.event_type, e.publish_date, e.publish_time_precision,
                       (SELECT COUNT(*) FROM prediction p WHERE p.event_id=e.event_id) AS predictions
                FROM event e WHERE e.stock_code=? AND e.publish_date BETWEEN ? AND ?
                ORDER BY e.publish_date DESC, e.event_id LIMIT 8
            """, (code, request.start, request.end))] for code in request.stocks}

    def _fail(self, job_id: str, error: Exception) -> None:
        if isinstance(error, ModelCallError):
            message = "AI 调用失败，请检查本机模型配置或连接后重新提交。"
        elif isinstance(error, ValueError):
            message = str(error)
        else:
            logging.exception("Strategy job %s failed", job_id)
            message = "任务执行失败，请查看工作台的服务日志。"
        self._update(job_id, status="failed", stage=None, error=message)

    def _prepare(self, job_id: str, request: ResearchRequest) -> None:
        try:
            if request.comparison == ALL_A_MOMENTUM:
                self._prepare_all_a(job_id, request)
                return
            sentiment_fingerprint = None
            daily = DAILY_STRATEGIES.get(request.comparison)
            historical = request.comparison == HISTORICAL_MOMENTUM
            data, coverage = load_research_data(
                self.db, request.stocks, request.start, request.end, None, allow_missing_stocks=True,
                prepare_quotes=(lambda symbols, days: prepare_historical_quotes(self.history_database, symbols, days))
                if historical else prepare_quotes, include_announcements=request.comparison in ANNOUNCEMENT_MODES,
                require_weekly=not daily,
                weekly_warmup=120 if historical else 20,
            )
            if request.sentiment_dataset:
                signals, audit = select_sentiment(self.sentiment_directory, request.sentiment_dataset,
                                                  request.stocks, data.days)
                data = replace(data, sentiment=signals)
                coverage.update(sentiment_rows=len(signals), sentiment_supplied=True,
                                sentiment_dataset={key: value for key, value in audit.items() if key != "rows"})
                sentiment_file = self._path(job_id, "sentiment.json")
                save_report(sentiment_file, audit)
                sentiment_fingerprint = sha256(sentiment_file.read_bytes()).hexdigest()
            if historical:
                plan = {"hypothesis": "对照历史候选池的 20、60、120 日价格动量", "rules": HistoricalRules().model_dump()}
                record = {}
                execution = execution_parameters(sorted(request.stocks))
            elif daily:
                schema, execution_settings, _, hypothesis, _, _ = daily
                plan = {"hypothesis": hypothesis, "rules": schema().model_dump()}
                record = {}
                execution = execution_settings(request.stocks[0])
            else:
                adapter = self.adapter_factory() if request.comparison == "standard" else None
                self._update(job_id, stage="plan")
                proposed, record = propose_plan(data, coverage, start=request.start, end=request.end, goal=request.goal,
                                                adapter=adapter, workbench=True, comparison=request.comparison)
                plan = proposed.model_dump()
                execution = execution_parameters(sorted(request.stocks), positive_only=len(request.stocks) == 1)
            archive = self._path(job_id, "announcements")
            if request.comparison in ANNOUNCEMENT_MODES and request.announcement_mode == "historically_reconstructed":
                from strategies.announcement_replay import with_announcement_replay
                self._update(job_id, stage="announcement_replay")
                with PoliteClient(timeout=15.0, max_retries=2) as client:
                    external, checks = discover_announcements(client, request.stocks, data.days[0], request.end)
                    data, coverage = with_announcement_replay(
                        self.db, data, coverage, start=request.start, end=request.end, adapter=adapter or self.adapter_factory(),
                        extra_events=external, prepare_original=lambda event: download_original(client, archive, event),
                    )
                coverage["announcements"]["provider_lookup"] = checks
            if request.comparison in ANNOUNCEMENT_MODES:
                archive_announcements(self.db, archive, data.announcements, coverage)
            qualification = require_signal_qualification(data, coverage, request.comparison, request.validation_mode)
            coverage["signal_qualification"] = qualification
            tape = self._historical_tape(request, data, coverage, job_id) if historical else None
            input_path = self._path(job_id, "inputs.json")
            save_report(input_path, {
                "data": freeze_inputs(data), "coverage": coverage, "model_call": record,
                **({"momentum_tape": tape} if tape is not None else {}),
            })
            self._update(job_id, status="awaiting_approval", stage=None, proposed_plan=plan,
                         coverage=coverage, evidence=self._evidence(request) if request.comparison in ANNOUNCEMENT_MODES else {},
                         inputs_file_sha256=sha256(input_path.read_bytes()).hexdigest(),
                         sentiment_file_sha256=sentiment_fingerprint,
                         execution=execution)
        except Exception as error:
            self._fail(job_id, error)

    def approve(self, job_id: str, rules: StrategyRules | SMARules | BollRules | HistoricalRules | dict) -> dict:
        with self.lock:
            job = self.get(job_id)
            if job["status"] != "awaiting_approval":
                raise JobConflict("任务当前无法确认，已开跑的任务参数已锁定")
            daily = DAILY_STRATEGIES.get(job["request"].get("comparison"))
            schema = (AllARules if job["request"].get("comparison") == ALL_A_MOMENTUM
                      else HistoricalRules if job["request"].get("comparison") == HISTORICAL_MOMENTUM
                      else daily[0] if daily else StrategyRules)
            if isinstance(rules, dict):
                if schema.model_fields.keys() - rules.keys():
                    raise ValueError("必须确认所有策略参数")
                rules = schema.model_validate(rules)
            elif not isinstance(rules, schema):
                raise ValueError("提交的参数与所选策略不匹配")
            if isinstance(rules, AllARules) and rules.exclude_st != job["request"]["all_a_exclude_st"]:
                raise ValueError("风险警示股口径已随数据准备冻结，请创建新任务调整")
            if isinstance(rules, (StrategyRules, HistoricalRules)) and len(job["request"]["stocks"]) < rules.top_n:
                raise ValueError("目标持股数不能超过股票池")
            if sum(row["status"] in ("preparing", "queued", "running", "reviewing") for row in self.list()) >= 8:
                raise JobConflict("正在处理的任务较多，请等现有任务完成")
            original = job["proposed_plan"]["rules"]
            approved = rules.model_dump()
            changes = {key: {"proposed": original[key], "approved": value}
                       for key, value in approved.items() if original[key] != value}
            confirmed = self._update(job_id, status="queued", stage=None, approved_rules=rules.model_dump(),
                                     approved_at=iso_ts(now()), changes=changes,
                                     strategy_id=fingerprint({"comparison": job["request"].get("comparison", "standard"),
                                                              "rules": approved, "cutoff": job["request"].get("all_a_decision_cutoff")}))
            self.workers.submit(self._run, confirmed)
        return confirmed

    def _run(self, job: dict) -> None:
        job_id = job["id"]
        try:
            payload = self._path(job_id, "inputs.json").read_bytes()
            if job.get("inputs_file_sha256") and job["inputs_file_sha256"] != sha256(payload).hexdigest():
                raise ValueError("回测输入封存后发生变化，请按原参数新建任务")
            if job.get("sentiment_file_sha256"):
                self._verified_sentiment_file(job)
            inputs = json.loads(payload)
            request = job["request"]
            comparison = request.get("comparison", "standard")
            stages = list(job.get("stages", []))

            def progress(phase):
                stages.append({"stage": phase, "at": iso_ts(now())})
                self._update(job_id, status="reviewing" if phase == "review" else "running", stage=phase,
                             stages=stages)

            data = restore_inputs(inputs["data"]) if comparison != ALL_A_MOMENTUM else None
            if comparison != ALL_A_MOMENTUM and "signal_qualification" in inputs["coverage"]:
                actual = require_signal_qualification(data, inputs["coverage"], comparison,
                                                      request.get("validation_mode", "exploratory"))
                if actual != inputs["coverage"]["signal_qualification"]:
                    raise ValueError("信号资格与冻结记录不一致")
            elif comparison != ALL_A_MOMENTUM and request.get("validation_mode") == "strict":
                raise ValueError("严格回测缺少冻结的信号资格")
            if comparison == ALL_A_MOMENTUM:
                progress("market")
                outcome = replay_all_a(inputs["all_a_tape"])
                report = {"schema_version": 2, "comparison": comparison, "engine": outcome["engine"],
                          "mode": "offline", "created_at": iso_ts(now()), "start": request["start"],
                          "end": request["end"], "stock_pool": [], "initial_cash": request["initial_cash"],
                          "goal": request["goal"], "plan": job["proposed_plan"], "coverage": inputs["coverage"],
                          "execution_parameters": job["execution"], "arms": {}, "all_a_momentum": outcome}
            elif comparison == HISTORICAL_MOMENTUM:
                progress("market")
                rules = HistoricalRules.model_validate(job["approved_rules"])
                tape = inputs["momentum_tape"]
                if tape["data"] != inputs["data"] or tape["coverage"] != inputs["coverage"]:
                    raise ValueError("历史动量资料与任务输入不一致")
                outcome = self._compare_historical(tape, request, job["approved_rules"])
                report = {"schema_version": 2, "comparison": comparison, "engine": tape["engine"],
                          "mode": "offline", "created_at": iso_ts(now()), "stock_pool": request["stocks"],
                          "start": request["start"], "end": request["end"], "initial_cash": request["initial_cash"],
                          "goal": request["goal"], "plan": {**job["proposed_plan"], "rules": rules.model_dump()},
                          "execution_parameters": job["execution"], "coverage": inputs["coverage"],
                          "arms": outcome.get("arms", {}), "frozen_inputs": inputs["data"],
                          "historical_momentum": outcome, "momentum_tape_sha256": tape["sha256"]}
            elif daily := DAILY_STRATEGIES.get(comparison):
                schema, _, execute, _, engine, arm = daily
                progress(arm)
                rules = schema.model_validate(job["approved_rules"])
                outcome, version = execute(data, request["start"], rules, request["initial_cash"])
                report = {"schema_version": 2, "comparison": comparison, "engine": engine,
                          "backtrader": version, "mode": "offline", "created_at": iso_ts(now()),
                          "stock_pool": request["stocks"], "start": request["start"], "end": request["end"],
                          "initial_cash": request["initial_cash"], "goal": request["goal"],
                          "plan": {**job["proposed_plan"], "rules": rules.model_dump()},
                          "execution_parameters": job["execution"], "coverage": inputs["coverage"],
                          "arms": {arm: outcome}, "frozen_inputs": inputs["data"],
                          "inputs_file_sha256": job["inputs_file_sha256"]}
            else:
                plan = ResearchPlan.model_validate({**job["proposed_plan"], "rules": job["approved_rules"]})
                try:
                    adapter = self.adapter_factory() if comparison == "standard" else None
                except ValueError:
                    adapter = None
                report = research(
                    data, inputs["coverage"], start=request["start"], end=request["end"],
                    goal=request["goal"], initial_cash=request["initial_cash"], approved_plan=plan,
                    plan_record=inputs["model_call"], adapter=adapter, single_stock_trend=len(request["stocks"]) == 1,
                    on_progress=progress, comparison=comparison,
                )
            report.update(job_id=job_id, proposed_plan=job["proposed_plan"], approved_at=job["approved_at"],
                          parameter_changes=job["changes"], archive_receipt_version=RECEIPT_VERSION)
            if request.get("failure_condition"):
                report["failure_condition"] = request["failure_condition"]
            if self._path(job_id, "announcements/index.json").is_file():
                report["announcement_archive"] = "announcements/index.json"
            if job.get("sentiment_file_sha256"):
                report["sentiment_archive"] = "sentiment.json"
            report["portfolio_report"] = build_portfolio_report(report, inputs)
            report_path = self._path(job_id, "report.json")
            save_report(report_path, report)
            save_receipt(report_path.parent, job, report)
            if verify_archive(report_path.parent, job)["status"] != "verified":
                raise ValueError("归档校验未通过，请检查任务文件后重新提交")
            self._update(job_id, status="completed", stage=None,
                         trial_outcomes=_trial_outcomes(report))
        except Exception as error:
            self._fail(job_id, error)

    def report(self, job_id: str, *, include_portfolio: bool = False) -> dict:
        job = self.get(job_id)
        if job.get("archive_required") and job["status"] != "completed":
            raise FileNotFoundError
        report = json.loads(self._path(job_id, "report.json").read_bytes())
        if include_portfolio and "portfolio_report" not in report:
            try:
                inputs = (json.loads(self._path(job_id, "inputs.json").read_bytes())
                          if report.get("all_a_momentum") else {})
                report["portfolio_report"] = {**build_portfolio_report(report, inputs), "origin": "derived_archive"}
            except (ArithmeticError, KeyError, OSError, TypeError, ValueError) as exc:
                logging.warning("Cannot derive portfolio report for %s: %s", job_id, exc)
        return report

    def trial_history(self, job_id: str) -> dict:
        job = self.get(job_id)
        event_log = self.trials.history(job.get("experiment_id", job["id"]))
        audit_path = self._path(job_id, "trial-audit.json")
        if job["status"] != "completed" or not audit_path.is_file():
            return event_log
        audit = json.loads(audit_path.read_bytes())
        if (audit.get("sha256") != fingerprint({key: value for key, value in audit.items() if key != "sha256"})
                or audit.get("archive_job_id") != job_id
                or audit.get("archive_report_sha256") != sha256(self._path(job_id, "report.json").read_bytes()).hexdigest()):
            raise ValueError("试验裁决与任务归档不一致")
        event_log["audit"] = {key: audit[key] for key in ("purpose", "sha256", "statistics")}
        review_path = self._path(job_id, "trial-review.json")
        if review_path.is_file():
            review = json.loads(review_path.read_bytes())
            if (review.get("audit_sha256") != audit["sha256"]
                    or review.get("sha256") != fingerprint({key: value for key, value in review.items() if key != "sha256"})):
                raise ValueError("失效证据与裁决报告不一致")
            event_log["review"] = review["notes"]
        return event_log

    def verify_archive(self, job_id: str) -> dict:
        job = self.get(job_id)
        if job["status"] != "completed":
            raise JobConflict("任务完成后才可校验归档")
        result = verify_archive(self._path(job_id, "report.json").parent, job)
        if result["status"] == "verified" and job["request"].get("comparison") == ALL_A_MOMENTUM:
            from scripts.verify_strategy_archive import replay_report
            result["replay"] = replay_report(self._path(job_id, "report.json").parent, self.report(job_id), job)
        if result["status"] == "verified" and job["request"].get("comparison") == HISTORICAL_MOMENTUM:
            from strategies.momentum_validation import first_difference
            from strategies.momentum_experiment import ENGINE
            from strategies.replay_versions import engine_hint
            inputs = json.loads(self._path(job_id, "inputs.json").read_bytes())
            engine = inputs["momentum_tape"]["engine"]
            if engine != ENGINE:
                result["replay"] = {"status": "version_required", "reason": engine_hint(engine, ENGINE)}
                return result
            actual = self._compare_historical(inputs["momentum_tape"], job["request"], job["approved_rules"])
            difference = first_difference(self.report(job_id)["historical_momentum"], actual)
            result["replay"] = ({"status": "different", "first_difference": difference} if difference else
                                {"status": "matched", "source_verification": "matched"})
        return result

    def export_archive(self, job_id: str, target) -> None:
        job = self.get(job_id)
        if job["status"] != "completed":
            raise JobConflict("任务完成后才可导出归档")
        write_bundle(self._path(job_id, "report.json").parent, job, target)

    def _verified_sentiment_file(self, job: dict) -> bytes:
        content = self._path(job["id"], "sentiment.json").read_bytes()
        if sha256(content).hexdigest() != job["sentiment_file_sha256"]:
            raise ValueError("情绪来源归档的指纹与登记记录不一致")
        return content

    def sentiment_file(self, job_id: str) -> bytes:
        job = self.get(job_id)
        if job["status"] != "completed" or not job.get("sentiment_file_sha256"):
            raise FileNotFoundError
        return self._verified_sentiment_file(job)

    def announcement_file(self, job_id: str, name: str) -> bytes:
        if self.get(job_id)["status"] != "completed" or not (
            name == "index.json" or re.fullmatch(r"[a-f0-9]{64}\.pdf", name)
        ):
            raise FileNotFoundError
        return self._path(job_id, f"announcements/{name}").read_bytes()
