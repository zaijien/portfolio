"""Read the local history and construct point-in-time research inputs."""

import csv
from contextlib import closing
from dataclasses import asdict
from datetime import date
from pathlib import Path

from quant import market, market_snapshot
from quant.calendar_source import SSE, load_calendar_source, market_of
from store.db import connect
from store.timeutil import parse_ts
from strategies.weekly_research import Bar, REPLAY_PUBLICATION_POLICY, ReplayData, Signal, weekly_windows


def _announcement_signals(path: Path, codes: list[str], start: str, end: str) -> tuple[list[Signal], dict]:
    placeholders = ",".join("?" for _ in codes)
    with closing(connect(path, readonly=True)) as db:
        rows = db.execute(f"""
            SELECT e.stock_code, e.publish_time, e.publish_time_precision, e.ingest_time,
                   e.event_id, r.finished_at, p.prediction_id, p.created_at,
                   p.as_of, p.information_cutoff_at, p.direction, p.p_up,
                   p.p_down, p.window_start, p.window_end, p.window_status, p.data_version
            FROM event e JOIN prediction p USING (event_id) JOIN run r USING (run_id)
            WHERE e.stock_code IN ({placeholders})
              AND e.publish_date BETWEEN ? AND ?
              AND r.agent = 'news_agent' AND r.status = 'success'
            ORDER BY p.prediction_id
        """, (*codes, start, end)).fetchall()
    signals = []
    coverage = {"cutoff_policy": REPLAY_PUBLICATION_POLICY, "prediction_rows": len(rows), "after_period": 0, "non_minute": 0,
                "unusable_window": 0, "eligible_signals": 0, "missing_times": 0, "recorded_times": {}}
    for row in rows:
        if row["publish_time_precision"] != "minute":
            coverage["non_minute"] += 1
            continue
        required = ("publish_time", "ingest_time", "as_of", "information_cutoff_at", "created_at", "finished_at")
        try:
            available = max(parse_ts(row[key]) for key in required)
        except (TypeError, ValueError):
            coverage["missing_times"] += 1
            continue
        if available.date().isoformat() > end:
            coverage["after_period"] += 1
            continue
        if (row["window_status"] != "valid" or not row["window_start"] or not row["window_end"]
                or row["window_end"] < available.date().isoformat()):
            coverage["unusable_window"] += 1
            continue
        score = {"up": 1.0, "flat": 0.0, "down": -1.0}[row["direction"]]
        if row["p_up"] is not None and row["p_down"] is not None:
            score = row["p_up"] - row["p_down"]
        signals.append(Signal(row["prediction_id"], row["stock_code"], available, score,
                              f'{row["event_id"]}/{row["data_version"]}',
                              valid_from=row["window_start"], valid_through=row["window_end"]))
        coverage["recorded_times"][row["prediction_id"]] = available.isoformat()
    coverage["eligible_signals"] = len(signals)
    return signals, coverage


def _sentiment_signals(path: Path | None, codes: list[str], start: str, end: str) -> list[Signal]:
    if path is None:
        return []
    signals = []
    seen = set()
    with path.open(encoding="utf-8-sig", newline="") as handle:
        rows = csv.DictReader(handle)
        required = {"id", "stock_code", "available_at", "score", "source"}
        if not required <= set(rows.fieldnames or []):
            raise ValueError("情绪 CSV 需要 id、stock_code、available_at、score、source")
        for row in rows:
            signal_id, code, available_at, value, source = (row[key] or "" for key in
                ("id", "stock_code", "available_at", "score", "source"))
            if not signal_id.strip() or not source.strip() or signal_id in seen:
                raise ValueError("情绪记录必须有唯一编号和可追溯来源")
            seen.add(signal_id)
            available = parse_ts(available_at)
            score = float(value)
            if not -1 <= score <= 1:
                raise ValueError(f"情绪分数应在 [-1, 1]，记录 {signal_id}")
            if code in codes and start <= available.date().isoformat() <= end:
                signals.append(Signal(signal_id, code, available, score, source))
    return signals


def load_research_data(path: Path, codes: list[str], start: str, end: str,
                       sentiment_csv: Path | None, *, allow_missing_stocks: bool = False,
                       allow_missing_index: bool = False,
                       prepare_quotes=None, include_announcements: bool = True,
                       require_weekly: bool = True, weekly_warmup: int = 20) -> tuple[ReplayData, dict]:
    if weekly_warmup not in (20, 120):
        raise ValueError("周度预热仅支持 20 或 120 个交易日")
    for day in (start, end):
        if date.fromisoformat(day).isoformat() != day:
            raise ValueError("日期格式为 YYYY-MM-DD")
    if start >= end:
        raise ValueError("研究开始日期必须早于结束日期")
    if not (1 <= len(codes) <= 30 and len(codes) == len(set(codes))) or any(
        len(code) != 6 or not code.isascii() or not code.isdigit() or market_of(code) != SSE for code in codes
    ):
        raise ValueError("指定 1 至 30 个不重复的上交所六位股票代码")
    source = load_calendar_source(SSE)
    if not source.verified or not source.coverage.verified_version(start, end, source.version):
        raise ValueError("研究期间需要已核验的上交所交易日历")
    previous = [
        day for day in source.calendar.dates if day < start
        and source.coverage.verified_version(day, start, source.version)
    ][-(weekly_warmup if require_weekly else 120):]
    days = previous + [day for day in source.calendar.dates if start <= day <= end]
    if require_weekly and (len(previous) < weekly_warmup or len(weekly_windows(days, start)) < 2):
        raise ValueError(f"研究期间需要 {weekly_warmup} 个已核验的预热交易日和至少两次可执行的周度调仓")
    if not require_weekly and len(days) - len(previous) < 2:
        raise ValueError("日线策略研究期间至少需要两个已核验交易日")

    symbols = [market.secid(code) for code in sorted(codes)]
    if require_weekly:
        symbols.insert(0, market.INDEX_SECID)
    downloaded = prepare_quotes(symbols, days) if prepare_quotes else None

    def read(symbol: str) -> tuple[dict[str, Bar], dict]:
        series = downloaded[symbol] if downloaded is not None else market_snapshot._read_bars(symbol, days)
        bars = {row["date"]: Bar(row["open"], row["close"], row.get("reference_close"), row.get("risk_warning"))
                for row in series["bars"]}
        return bars, {key: series[key] for key in ("source", "missing_dates", "conflict_dates", "download_error",
                                                 "confirmed_suspensions", "suspension_evidence")
                      if key in series}

    index, market_info = {}, {"not_required": True}
    if require_weekly:
        index, market_info = read(market.INDEX_SECID)
        if len(index) != len(days) and not allow_missing_index:
            conflicts = market_info.get("conflict_dates")
            detail = market_info.get("download_error") or ("行情来源冲突 " + "、".join(conflicts) if conflicts else None)
            raise ValueError("上证指数缺少研究期或预热期日线" + (f"（{detail}）" if detail else ""))
    stocks = {}
    stock_info = {}
    for code in sorted(codes):
        stocks[code], stock_info[code] = read(market.secid(code))
        if not stocks[code] and not allow_missing_stocks:
            raise ValueError(f"{code} 缺少本地日线，股票池需要明确固定")
    announcements, announcement_info = (
        _announcement_signals(path, codes, previous[0], end) if include_announcements else ([], {})
    )
    sentiment = _sentiment_signals(sentiment_csv, codes, previous[0], end)
    evidence = {"calendar_version": source.version,
                "calendar_coverage": source.coverage.verified_version(previous[0], end, source.version),
                "market": market_info, "stocks": stock_info, "announcements": announcement_info,
                "announcement_mode": "recorded_in_time" if include_announcements else "not_used",
                "sentiment_rows": len(sentiment), "sentiment_supplied": sentiment_csv is not None}
    return ReplayData(days, stocks, index, announcements, sentiment), evidence


def freeze_inputs(data: ReplayData) -> dict:
    def bar_records(bars: dict[str, Bar]) -> dict:
        return {day: {key: value for key, value in asdict(bar).items() if value is not None}
                for day, bar in bars.items()}

    return {
        "days": data.days,
        "stocks": {code: bar_records(bars) for code, bars in data.stocks.items()},
        "index": bar_records(data.index),
        "announcements": [signal.as_record() for signal in data.announcements],
        "sentiment": [signal.as_record() for signal in data.sentiment],
    }


def restore_inputs(frozen: dict) -> ReplayData:
    return ReplayData(
        frozen["days"],
        {code: {day: Bar(**row) for day, row in bars.items()} for code, bars in frozen["stocks"].items()},
        {day: Bar(**row) for day, row in frozen["index"].items()},
        [Signal(**{**row, "available_at": parse_ts(row["available_at"])}) for row in frozen["announcements"]],
        [Signal(**{**row, "available_at": parse_ts(row["available_at"])}) for row in frozen["sentiment"]],
    )
