"""行情与交易日历。

数据源：东方财富日线接口（与数据探针同源，已验证可用）。
**取 fqt=0（不复权）**：H3 判断的是「当时能不能成交、成交在什么价」，
必须用当时真实可见的价格。复权序列只用于收益计算，且这里不涉及跨除权日的长持有。

交易日历从指数日线派生：指数有 bar 的日期就是交易日。这比手工维护节假日表可靠，
也不会因为某只个股停牌而把交易日误判成非交易日。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
from concurrent.futures import Future
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from itertools import groupby
from pathlib import Path
from threading import Lock
from typing import Callable

import pandas as pd

from combo.calendar import CalendarUnavailable, load_calendar_from_cache
from data_layer.http import PoliteClient
from quant.coverage import bind_coverage, covers_verified, find_manifest
from store.timeutil import MARKET_CLOSE, parse_ts

KLINE_URL = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
FIELDS2 = "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61"
CACHE_DIR = Path(__file__).resolve().parent.parent / "data" / "raw" / "market"
MARKET_PROVENANCE = "market_provenance"
MARKET_INTEGRITY = "market_integrity"
LEGACY_CACHE_NAME = re.compile(r"\d{6}_\d{8}_\d{8}_fqt\d+\.parquet")
DAILY_CACHE_RANGE = re.compile(r"(\d{8})_(\d{8})_fqt0\.parquet")

COLUMNS = ["date", "open", "close", "high", "low", "volume", "amount", "amplitude", "pct_chg", "change", "turnover"]


class MarketDataError(RuntimeError):
    pass


_active_request_scope = ContextVar("market_request_scope", default=None)


class MarketRequestScope:
    """Share concurrent identical requests for the lifetime of one run."""

    def __init__(self) -> None:
        self._pending: dict[tuple, Future] = {}
        self._lock = Lock()
        self.shared_requests = 0

    @contextmanager
    def activate(self, information_cutoff: str):
        token = _active_request_scope.set((self, information_cutoff))
        try:
            yield
        finally:
            _active_request_scope.reset(token)

    def request(self, key: tuple, load: Callable[[], pd.DataFrame]) -> pd.DataFrame:
        with self._lock:
            pending = self._pending.get(key)
            owner = pending is None
            if owner:
                pending = self._pending[key] = Future()
            else:
                self.shared_requests += 1
        if not owner:
            return pending.result().copy(deep=True)
        try:
            frame = load()
            pending.set_result(frame.copy(deep=True))
            return frame
        except BaseException as exc:
            pending.set_exception(exc)
            raise
        finally:
            with self._lock:
                del self._pending[key]


def daily_data_end(as_of: str) -> date:
    """Use only daily bars whose Shanghai trading session has closed."""
    local = parse_ts(as_of)
    return local.date() - timedelta(days=local.time() < MARKET_CLOSE)


def market_data_version(frame: pd.DataFrame | None) -> str | None:
    if frame is None:
        return None
    return frame.attrs.get(MARKET_PROVENANCE, {}).get("data_version")


def secid(code: str) -> str:
    """股票代码 → 东财 secid。1=沪市，0=深市。"""
    if code.startswith(("60", "68", "90")):
        return f"1.{code}"
    if code.startswith(("00", "30", "20")):
        return f"0.{code}"
    raise MarketDataError(f"无法判断交易所: {code}")


def fetch_daily(
    client: PoliteClient, *, code: str, beg: str, end: str, adjust: int = 0,
    secid_override: str | None = None,
) -> pd.DataFrame:
    """取日线。beg/end 为 YYYYMMDD。返回按日期升序的 DataFrame。

    `secid_override` 用于指数：指数代码与个股代码会撞车
    （上证指数 000001 与平安银行 000001 完全相同），只靠代码前缀会把指数取成股票。
    """
    sid = secid_override or secid(code)
    params = {
        "secid": sid,
        "fields1": "f1,f2,f3,f4,f5,f6",
        "fields2": FIELDS2,
        "klt": 101,
        "fqt": adjust,
        "beg": beg,
        "end": end,
        "lmt": 100000,
    }
    response = client.get(KLINE_URL, params=params)
    if response.status_code != 200:
        raise MarketDataError(f"{code} 行情请求失败: HTTP {response.status_code}")
    payload = response.json()
    data = payload.get("data")
    if not data or not data.get("klines"):
        return pd.DataFrame(columns=COLUMNS)

    rows = [line.split(",") for line in data["klines"]]
    frame = pd.DataFrame(rows, columns=COLUMNS)
    for column in ("open", "close", "high", "low", "volume", "amount", "pct_chg", "change"):
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    return frame


def _read_cached(path: Path) -> pd.DataFrame | None:
    """读缓存；空表或损坏视为未命中（返回 None），由调用方重新取数。

    空表不能当作"该区间无数据"——一次接口异常就可能写入空表，
    之后所有调用都会静默读到空，形成事实上的数据投毒。
    """
    try:
        frame = pd.read_parquet(path, engine="pyarrow")
    except Exception:  # noqa: BLE001 - 损坏文件按未命中处理，重新取数覆盖
        return None
    if frame.empty or "date" not in frame.columns:
        return None
    return frame


def _write_cached(frame: pd.DataFrame, path: Path) -> None:
    """原子落盘：每次写入独占一个临时文件，写完再替换。

    临时文件名必须唯一：两个进程/线程同时写同一缓存键时，若共用固定
    `.tmp`，它们会互相覆盖，或一个已改名导致另一个 os.replace 失败。
    """
    fd, tmp_name = tempfile.mkstemp(
        prefix=f"{path.name}.", suffix=".tmp", dir=path.parent,
    )
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        frame.to_parquet(tmp, index=False, engine="pyarrow")
        _replace_with_retry(tmp, path)
    except BaseException:
        # 只清理本次的临时文件；已有缓存保持原样可读
        tmp.unlink(missing_ok=True)
        raise


def _replace_with_retry(tmp: Path, path: Path, *, attempts: int = 5) -> None:
    """Windows 上替换目标文件可能瞬时被占用（另一个写入者或读者）。

    退避重试后仍失败才抛出——此时临时文件由调用方清理，旧缓存不受影响。
    """
    for attempt in range(attempts):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == attempts - 1:
                raise
            time.sleep(0.02 * (attempt + 1))


def _data_version(frame: pd.DataFrame) -> str:
    """Fingerprint the ordered data and schema independently of fetch time."""
    schema = list(zip(frame.columns, map(str, frame.dtypes)))
    digest = hashlib.sha256(json.dumps(schema).encode("utf-8"))
    row_hashes = pd.util.hash_pandas_object(frame, index=False)
    digest.update(row_hashes.to_numpy(dtype="<u8").tobytes())
    return f"daily-v1:{digest.hexdigest()}"


def archive_legacy_cache(directory: Path) -> list[str]:
    """Archive unqualified filenames without inferring a provider identity."""
    archived = []
    for path in sorted(directory.iterdir()):
        if not path.is_file() or not LEGACY_CACHE_NAME.fullmatch(path.name):
            continue
        archive = directory / "legacy"
        archive.mkdir(exist_ok=True)
        target = archive / path.name
        try:
            os.link(path, target)
        except FileExistsError:
            # Resume a move interrupted after creating the archive link.
            if not path.samefile(target):
                raise
        path.unlink()
        archived.append(path.name)
    return archived


def _invalid_bars(frame: pd.DataFrame, beg: str, end: str) -> str | None:
    price_columns = ["open", "high", "low", "close"]
    if not {"date", *price_columns}.issubset(frame.columns):
        return "missing_date_or_ohlc"
    dates = frame["date"].astype("string")
    parsed = pd.to_datetime(dates, format="%Y-%m-%d", errors="coerce")
    if parsed.isna().any() or not parsed.dt.strftime("%Y-%m-%d").eq(dates).all():
        return "invalid_date"
    if not dates.is_monotonic_increasing or not dates.is_unique:
        return "unordered_or_duplicate_dates"
    if dates.iloc[0] < to_iso(beg) or dates.iloc[-1] > to_iso(end):
        return "date_outside_request"
    prices = frame[price_columns].apply(pd.to_numeric, errors="coerce")
    if prices.isna().any().any() or (prices <= 0).any().any() or prices.isin([float("inf")]).any().any():
        return "invalid_ohlc"
    if (prices["low"] > prices[["open", "close"]].min(axis=1)).any() or (
        prices["high"] < prices[["open", "close"]].max(axis=1)
    ).any():
        return "inconsistent_ohlc"
    return None


def _verified_dates(sid: str, beg: str, end: str) -> tuple[list[str], str] | None:
    # Only Shanghai currently has a verified exchange calendar.
    if not sid.startswith("1."):
        return
    start, finish = to_iso(beg), to_iso(end)
    manifest = find_manifest("SSE")
    if not covers_verified(manifest, start, finish):
        return
    try:
        days, version = load_calendar_from_cache(CACHE_DIR)
    except CalendarUnavailable:
        return
    bound = bind_coverage(manifest, days, version, calendar_id="SSE", source_secid=INDEX_SECID)
    if bound is None or not covers_verified(bound, start, finish):
        return
    return [day for day in days if start <= day <= finish], bound.verified_version(start, finish, version)


def _set_integrity(frame: pd.DataFrame, coverage: tuple[list[str], str] | None) -> None:
    result = {"status": "unverified", "reason": "no_verified_calendar", "rows": len(frame)}
    frame.attrs[MARKET_INTEGRITY] = result
    if coverage is None:
        return
    days, version = coverage
    expected = set(days)
    observed = set(frame["date"].astype(str))
    missing, extra = sorted(expected - observed), sorted(observed - expected)
    result.update(calendar_version=version, missing_dates=missing, unexpected_dates=extra)
    if extra or missing:
        result.update(status="partial", reason="calendar_dates_differ")
    else:
        result.update(status="complete", reason="matches_verified_calendar")


def _recorded_provenance(frame: pd.DataFrame, request: dict) -> dict | None:
    provenance = frame.attrs.get(MARKET_PROVENANCE)
    if (
        isinstance(provenance, dict)
        and provenance.get("status") == "recorded"
        and provenance.get("schema_version") == 1
        and isinstance(provenance.get("fetched_at"), str)
        and provenance["fetched_at"]
        and all(provenance.get(key) == value for key, value in request.items())
        and provenance.get("data_version") == _data_version(frame)
    ):
        return provenance
    return None


def _fetch_daily_cache(
    client: PoliteClient, code: str, request: dict, path: Path,
) -> pd.DataFrame:
    sid = request["secid"]
    beg, end = request["requested_start"], request["requested_end"]
    frame = fetch_daily(
        client, code=code, beg=beg, end=end, adjust=request["adjust"], secid_override=sid,
    )
    if frame.empty:
        frame.attrs[MARKET_PROVENANCE] = {"status": "unavailable"}
        frame.attrs[MARKET_INTEGRITY] = {"status": "missing", "reason": "empty_response", "rows": 0}
        return frame

    issue = _invalid_bars(frame, beg, end)
    if issue:
        raise MarketDataError(f"{sid} 日线未通过完整性校验: {issue}")

    frame.attrs[MARKET_PROVENANCE] = {
        **request,
        "status": "recorded",
        "schema_version": 1,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "data_version": _data_version(frame),
        "rows": len(frame),
        "first_date": str(frame["date"].iloc[0]),
        "last_date": str(frame["date"].iloc[-1]),
    }
    _write_cached(frame, path)
    return frame


def _reuse_daily(
    tag: str,
    request: dict,
    coverage: tuple[list[str], str],
    fetch_gap: Callable[[str, str], pd.DataFrame],
) -> pd.DataFrame | None:
    days, _ = coverage
    if not days:
        return None
    first, last = to_compact(days[0]), to_compact(days[-1])
    window_start = to_iso(request["requested_start"])
    window_end = to_iso(request["requested_end"])
    expected = set(days)
    candidates = []
    for path in sorted(CACHE_DIR.glob(f"{tag}_*_fqt0.parquet")):
        interval = DAILY_CACHE_RANGE.fullmatch(path.name.removeprefix(f"{tag}_"))
        if interval is None:
            continue
        start, end = interval.groups()
        if start > last or end < first:
            continue
        frame = _read_cached(path)
        if frame is None or _invalid_bars(frame, start, end):
            continue
        dates = frame["date"].astype(str)
        if set(dates[dates.between(window_start, window_end)]) - expected:
            continue
        provenance = _recorded_provenance(frame, {**request, "requested_start": start, "requested_end": end})
        if provenance:
            candidates.append((provenance, frame))

    remaining = expected.copy()
    parts = []
    sources = []
    # Prefer the newest recorded observation for overlapping trading days.
    for provenance, frame in sorted(candidates, key=lambda item: item[0]["fetched_at"], reverse=True):
        part = frame[frame["date"].astype(str).isin(remaining)]
        if not part.empty:
            dates = part["date"].astype(str).tolist()
            parts.append(part)
            sources.append({"dates": dates, "provenance": provenance})
            remaining.difference_update(dates)
        if not remaining:
            break
    if not parts:
        return None

    for missing, group in groupby(days, key=remaining.__contains__):
        if not missing:
            continue
        gap = list(group)
        frame = fetch_gap(to_compact(gap[0]), to_compact(gap[-1]))
        if not frame.empty:
            parts.append(frame)
            sources.append({"dates": frame["date"].astype(str).tolist(), "provenance": frame.attrs[MARKET_PROVENANCE]})

    columns = parts[0].columns
    if any(not part.columns.equals(columns) for part in parts[1:]):
        return None
    for part in parts:
        part.attrs = {}
    combined = pd.concat(parts, ignore_index=True).sort_values("date", ignore_index=True)
    combined.attrs[MARKET_PROVENANCE] = {
        **request, "status": "composed", "schema_version": 1,
        "data_version": _data_version(combined), "sources": sources,
    }
    _set_integrity(combined, coverage)
    return combined


def cached_daily(
    client: PoliteClient, *, code: str, beg: str, end: str, adjust: int = 0,
    secid_override: str | None = None,
) -> pd.DataFrame:
    """带本地缓存。缓存键包含 secid，避免指数与同名股票互相覆盖。

    **空结果不落盘**：接口返回空可能是一次异常，若缓存下来，该区间会被
    永久标记为"无数据"且不再重试。空表只返回给调用方，不写文件。

    来源与完整性通过 frame.attrs[MARKET_PROVENANCE] 和
    frame.attrs[MARKET_INTEGRITY] 查询。历史文件没有来源时标记为 unknown。
    """
    sid = secid_override or secid(code)
    active = _active_request_scope.get()
    if active is None:
        return _cached_daily(client, code, sid, beg, end, adjust)
    scope, cutoff = active
    if end > to_compact(daily_data_end(cutoff)):
        raise MarketDataError("行情请求区间超出本次分析的信息截止时间")
    key = (CACHE_DIR, KLINE_URL, sid, "daily", beg, end, adjust, cutoff)
    return scope.request(key, lambda: _cached_daily(client, code, sid, beg, end, adjust))


def _cached_daily(client: PoliteClient, code: str, sid: str, beg: str, end: str, adjust: int) -> pd.DataFrame:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    tag = sid.replace(".", "_")
    path = CACHE_DIR / f"{tag}_{beg}_{end}_fqt{adjust}.parquet"
    request = {
        "provider": "eastmoney",
        "source_url": KLINE_URL,
        "secid": sid,
        "period": "daily",
        "adjust": adjust,
        "requested_start": beg,
        "requested_end": end,
    }
    coverage = _verified_dates(sid, beg, end)
    if path.exists():
        cached = _read_cached(path)
        if cached is not None and _invalid_bars(cached, beg, end) is None:
            if _recorded_provenance(cached, request) is None:
                cached.attrs[MARKET_PROVENANCE] = {"status": "unknown"}
            _set_integrity(cached, coverage)
            return cached
    if adjust == 0 and coverage is not None:
        def fetch_gap(start: str, end: str) -> pd.DataFrame:
            return _fetch_daily_cache(
                client, code, {**request, "requested_start": start, "requested_end": end},
                CACHE_DIR / f"{tag}_{start}_{end}_fqt0.parquet",
            )

        reused = _reuse_daily(
            tag, request, coverage, fetch_gap,
        )
        if reused is not None:
            return reused
    frame = _fetch_daily_cache(client, code, request, path)
    if not frame.empty:
        _set_integrity(frame, coverage)
    return frame


@dataclass
class Calendar:
    dates: list[str]

    def __post_init__(self) -> None:
        self._index = {d: i for i, d in enumerate(self.dates)}

    def __len__(self) -> int:
        return len(self.dates)

    def contains(self, day: str) -> bool:
        return day in self._index

    def shift(self, day: str, offset: int) -> str | None:
        """把日期按交易日平移。

        若 day 本身不是交易日（例如公告在周六发布），先落到**之后的第一个交易日**再平移。
        这正是 H3 对 day 精度样本采用的保守规则：不知道几点公开，就不得假设开盘前可用。
        """
        start = self._first_on_or_after(day)
        if start is None:
            return None
        position = self._index[start] + offset
        if position < 0 or position >= len(self.dates):
            return None
        return self.dates[position]

    def _first_on_or_after(self, day: str) -> str | None:
        if day in self._index:
            return day
        for candidate in self.dates:
            if candidate >= day:
                return candidate
        return None

    def next_trading_day_after(self, day: str) -> str | None:
        """严格晚于 day 的第一个交易日。"""
        for candidate in self.dates:
            if candidate > day:
                return candidate
        return None

    def previous(self, day: str) -> str | None:
        position = self._index.get(day)
        if position is None or position == 0:
            return None
        return self.dates[position - 1]

    def span_index(self, start: str, end: str) -> list[str]:
        return [d for d in self.dates if start <= d <= end]


INDEX_CODE = "000001"       # 上证指数（仅显示用；身份以 securities 表为准）
#: 指数必须显式给 secid：000001 同时是平安银行的代码，只靠前缀会把指数取成股票
INDEX_SECID = "1.000001"


def cached_daily_security(
    conn, client: PoliteClient, security, beg: str, end: str, adjust: int = 0
) -> pd.DataFrame:
    """按标的身份取数。所有调用方都应走这里，而不是拿裸代码猜交易所。"""
    return cached_daily(
        client,
        code=security.ticker,
        beg=beg,
        end=end,
        adjust=adjust,
        secid_override=security.symbol("eastmoney"),
    )


def load_calendar(client: PoliteClient, *, beg: str, end: str, secid: str) -> Calendar:
    """交易日历必须由调用方显式给出指数的 provider symbol（不猜）。"""
    frame = cached_daily(client, code="000001", beg=beg, end=end, adjust=0, secid_override=secid)
    if frame.empty:
        raise MarketDataError("未能取得交易日历（指数日线为空）")
    return Calendar(dates=[str(d) for d in frame["date"].tolist()])


def to_compact(day: date | str) -> str:
    if isinstance(day, date):
        return day.strftime("%Y%m%d")
    return day.replace("-", "")


def to_iso(day: str) -> str:
    return f"{day[:4]}-{day[4:6]}-{day[6:8]}"
