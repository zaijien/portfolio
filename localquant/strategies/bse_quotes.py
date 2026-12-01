"""Evidence-backed BSE daily quote retrieval from the existing Eastmoney source."""

from itertools import groupby
import re

import pandas as pd

from data_layer.http import AccessBlocked, PoliteClient
from quant import market, market_snapshot
from store.timeutil import iso_ts, now
from strategies.research_quotes import archive_response


def bse_quotes(code: str, days: list[str], *, download: bool) -> dict:
    if not re.fullmatch(r"920[0-9]{3}", code):
        raise ValueError("北交所日线补采需要经核验的供应商代码映射")
    directory = market.CACHE_DIR / "bse-research"
    symbol = f"BSE.{code}"
    def read():
        return market_snapshot._read_bars(symbol, days, combine=True, cache_dir=directory)

    result = read()
    if not download or not result["missing_dates"]:
        return result
    with PoliteClient(timeout=12, max_retries=2) as client:
        missing = set(result["missing_dates"])
        errors = []
        for needed, group in groupby(days, key=missing.__contains__):
            if not needed:
                continue
            span = list(group)
            try:
                _fetch(client, directory, symbol, code, span)
            except AccessBlocked as error:
                errors.append({"start": span[0], "end": span[-1], "reason": str(error)})
                break
            except (OSError, RuntimeError, ValueError, KeyError, TypeError) as error:
                errors.append({"start": span[0], "end": span[-1], "reason": str(error)})
    return {**read(), "download_errors": errors}


def _fetch(client, directory, symbol: str, code: str, days: list[str]) -> None:
    begin, end = map(market.to_compact, (days[0], days[-1]))
    params = {"secid": f"0.{code}", "fields1": "f1,f2,f3,f4,f5,f6", "fields2": market.FIELDS2,
              "klt": 101, "fqt": 0, "beg": begin, "end": end}
    response = client.get(market.KLINE_URL, params=params)
    if response.status_code != 200:
        raise ValueError(f"东方财富日线返回 HTTP {response.status_code}")
    payload = response.json()
    fetched_at = iso_ts(now())
    source = {"provider": "eastmoney", "request": params, "fetched_at": fetched_at, "response": payload}
    digest = archive_response(directory, source)
    series = payload.get("data")
    if not series:
        return
    if series.get("code") != code or series.get("market") != 0:
        raise ValueError("北交所日线响应证券身份与请求不符")
    rows = [line.split(",") for line in series.get("klines", [])]
    if not rows:
        return
    frame = pd.DataFrame(rows, columns=market.COLUMNS)
    if set(frame["date"]) - set(days):
        raise ValueError("北交所日线返回了未核验的会话")
    frame = frame[market_snapshot.BAR_COLUMNS].copy()
    for field in market_snapshot.BAR_COLUMNS[1:]:
        frame[field] = pd.to_numeric(frame[field], errors="coerce")
    if issue := market._invalid_bars(frame, begin, end):
        raise ValueError(f"北交所日线校验失败（{issue}）")
    if not frame["volume"].between(0, float("inf"), inclusive="left").all():
        raise ValueError("北交所日线成交量无效")
    frame.attrs[market.MARKET_PROVENANCE] = {
        "status": "recorded", "schema_version": 1, "provider": "eastmoney", "secid": symbol,
        "period": "daily", "adjust": 0, "fetched_at": fetched_at, "data_version": market._data_version(frame),
        "requested_start": begin, "requested_end": end, "response_sha256": digest,
    }
    market._write_cached(frame, directory / f"{symbol.replace('.', '_')}_{begin}_{end}_fqt0.parquet")
