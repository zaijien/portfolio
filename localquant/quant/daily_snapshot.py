"""Frozen daily technical views reconstructed from verified local calendar coverage."""

from datetime import date
from hashlib import sha256
import json
from math import isfinite
import re
from statistics import fmean

from quant import market
from quant.calendar_source import SSE, load_calendar_source
from quant.market_snapshot import _read_bars
from store.timeutil import iso_ts, parse_ts


SCHEMA = 1
METHOD = "daily-technical-v1"
SECURITY = re.compile(r"(?:60|68)[0-9]{4}")
PRICE_FIELDS = ("open", "high", "low", "close")


def _ema(values: list[float], period: int) -> list[float]:
    if len(values) < period:
        return []
    result = [fmean(values[:period])]
    alpha = 2 / (period + 1)
    for value in values[period:]:
        result.append(result[-1] + alpha * (value - result[-1]))
    return result


def _rsi(values: list[float], period: int = 14) -> float | None:
    if len(values) <= period:
        return None
    changes = [current - previous for previous, current in zip(values, values[1:])]
    gain = fmean(max(0, change) for change in changes[:period])
    loss = fmean(max(0, -change) for change in changes[:period])
    for change in changes[period:]:
        gain = (gain * (period - 1) + max(0, change)) / period
        loss = (loss * (period - 1) + max(0, -change)) / period
    return 50.0 if gain == loss == 0 else 100.0 * gain / (gain + loss)


def _number(value) -> bool:
    return type(value) in (int, float) and isfinite(value)


def _series(expected: list[str], bars: list[dict]) -> dict:
    by_date = {}
    for row in bars:
        day = row["date"]
        if day in by_date:
            raise ValueError(f"重复日线 {day}")
        prices = [row[field] for field in PRICE_FIELDS]
        if not all(_number(price) and price > 0 for price in prices):
            raise ValueError(f"无效价格 {day}")
        open_, high, low, close = prices
        if high < max(open_, close) or low > min(open_, close):
            raise ValueError(f"开高低收关系异常 {day}")
        by_date[day] = row
    if set(by_date) - set(expected):
        raise ValueError("冻结行情包含窗口之外的日期")
    missing = [day for day in expected if day not in by_date]
    zero = [day for day in expected if day in by_date and by_date[day]["volume"] == 0]
    unknown_volume = [day for day in expected if day in by_date and
                      (not _number(by_date[day]["volume"]) or by_date[day]["volume"] < 0)]
    unavailable = set(missing + zero + unknown_volume)
    contiguous = []
    for day in reversed(expected):
        if day in unavailable:
            break
        contiguous.append(by_date[day])
    contiguous.reverse()
    closes = [row["close"] for row in contiguous]
    averages = {str(period): fmean(closes[-period:]) if len(closes) >= period else None
                for period in (5, 20, 60)}
    returns = {str(period): closes[-1] / closes[-period - 1] - 1 if len(closes) > period else None
               for period in (5, 20)}
    fast, slow = _ema(closes, 12), _ema(closes, 26)
    macd = [left - right for left, right in zip(fast[14:], slow)]
    signal = _ema(macd, 9)
    volumes = [row["volume"] for row in contiguous]
    return {"status": ("missing" if not bars else "partial" if unavailable else "complete"),
            "missing_dates": missing, "zero_volume_dates": zero, "unknown_volume_dates": unknown_volume,
            "trailing_usable_sessions": len(closes), "last_usable_session": contiguous[-1]["date"] if contiguous else None,
            "metrics": {"close_returns": returns, "sma": averages, "rsi_14": _rsi(closes),
                        "macd_12_26_9": {"line": macd[-1] if macd else None, "signal": signal[-1] if signal else None,
                                         "histogram": macd[-1] - signal[-1] if signal else None},
                        "volume_5_vs_prior_15": fmean(volumes[-5:]) / fmean(volumes[-20:-5])
                        if len(volumes) >= 20 else None}}


def _hash(body: dict) -> str:
    return sha256(json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                             allow_nan=False).encode("utf-8")).hexdigest()


def _ids(stock_code: str) -> dict:
    if not SECURITY.fullmatch(stock_code):
        raise ValueError("首版支持沪市普通股及对应上证指数对照，请填写 6 位沪市股票代码")
    return {"stock": market.secid(stock_code), "benchmark": market.INDEX_SECID}


def _metrics_result(expected: list[str], inputs: dict) -> dict:
    series = {key: _series(expected, source["bars"]) for key, source in inputs.items()}
    stock = series["stock"]["metrics"]["close_returns"]
    benchmark = series["benchmark"]["metrics"]["close_returns"]
    relative = {period: value - benchmark[period] if value is not None and benchmark[period] is not None else None
                for period, value in stock.items()}
    return {"series": series, "stock_minus_benchmark_return": relative}


def capture(stock_code: str, start: str, as_of: str) -> dict:
    identifiers = _ids(stock_code)
    if date.fromisoformat(start).isoformat() != start:
        raise ValueError("起始日期须为 YYYY-MM-DD")
    cutoff = iso_ts(parse_ts(as_of))
    last_closed = market.daily_data_end(cutoff).isoformat()
    if start > last_closed or (date.fromisoformat(last_closed) - date.fromisoformat(start)).days > 366:
        raise ValueError("日线窗口须介于 1 日和 367 个自然日之间")
    source = load_calendar_source(SSE)
    version = source.coverage.verified_version(start, last_closed, source.version) if source.verified else None
    if not version:
        raise ValueError(f"窗口交易日历覆盖未核验：{source.reason or 'range_unverified'}")
    expected = [day for day in source.calendar.dates if start <= day <= last_closed]
    if not expected:
        raise ValueError("窗口内没有已收盘交易日")
    inputs = {}
    for key, secid in identifiers.items():
        selected = _read_bars(secid, expected)
        inputs[key] = {"secid": secid, "bars": selected["bars"], "source": selected["source"]}
    body = {"schema_version": SCHEMA, "method": METHOD, "kind": "reconstructed_from_local_daily_cache",
            "historical_availability_verified": False, "stock_code": stock_code, "adjust": 0, "start": start,
            "as_of": cutoff, "closed_through": last_closed, "calendar_version": version, "sessions": expected,
            "inputs": inputs, "result": _metrics_result(expected, inputs)}
    return {**body, "sha256": _hash(body)}


def verify(snapshot: dict) -> None:
    body = {key: value for key, value in snapshot.items() if key != "sha256"}
    if snapshot["schema_version"] != SCHEMA or snapshot["method"] != METHOD or _hash(body) != snapshot["sha256"]:
        raise ValueError("快照指纹或技术指标版本不一致")
    if (snapshot["kind"] != "reconstructed_from_local_daily_cache" or
            snapshot["historical_availability_verified"] is not False or snapshot["adjust"] != 0):
        raise ValueError("快照用途或价格口径不匹配")
    expected = snapshot["sessions"]
    closed = market.daily_data_end(snapshot["as_of"]).isoformat()
    if (not expected or expected != sorted(set(expected)) or snapshot["closed_through"] != closed
            or not snapshot["start"] <= expected[0] <= expected[-1] <= closed):
        raise ValueError("快照交易日与收盘边界不匹配")
    if {key: value["secid"] for key, value in snapshot["inputs"].items()} != _ids(snapshot["stock_code"]):
        raise ValueError("个股与指数标识不匹配")
    result = _metrics_result(expected, snapshot["inputs"])
    if result != snapshot["result"]:
        raise ValueError("保存的指标与离线复算不一致")
