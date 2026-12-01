"""标的身份：系统内唯一标识一个可交易/可观测对象。

ADR-007 的教训：裸代码不能作为身份。`000001` 同时是上证指数和平安银行，
只按前缀猜交易所让 H3 的基准收益算错了整整一个实验。

规则：
  - 系统内部只用 `instrument_id`（如 `CN_INDEX_SSE_000001`）；
  - 交易所、类型、ticker、供应商符号分开存；
  - 按 ticker 查必须显式给类型，否则抛歧义错误——**不允许猜**。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

INDEX_INSTRUMENT_ID = "CN_INDEX_SSE_000001"

_EXCHANGE_BY_BOARD = {
    "sse_main": "SSE",
    "star": "SSE",
    "szse_main": "SZSE",
    "chinext": "SZSE",
    "bse": "BSE",
}


class AmbiguousInstrument(ValueError):
    """裸 ticker 对应多个标的，必须显式指定类型或交易所。"""


@dataclass(frozen=True)
class Security:
    instrument_id: str
    instrument_type: str
    exchange: str
    ticker: str
    name: str | None
    provider_symbols: dict[str, str]

    def symbol(self, provider: str = "eastmoney") -> str:
        try:
            return self.provider_symbols[provider]
        except KeyError:
            raise KeyError(
                f"{self.instrument_id} 没有 {provider} 的符号；已有 {sorted(self.provider_symbols)}"
            ) from None


def make_instrument_id(instrument_type: str, exchange: str, ticker: str) -> str:
    kind = instrument_type.upper()
    return f"CN_{kind}_{exchange.upper()}_{ticker}"


def stock_instrument_id(board: str, ticker: str) -> str:
    exchange = _EXCHANGE_BY_BOARD.get(board)
    if exchange is None:
        raise ValueError(f"未知板块 {board!r}，无法确定交易所")
    return make_instrument_id("stock", exchange, ticker)


def _row_to_security(row: Any) -> Security:
    return Security(
        instrument_id=row["instrument_id"],
        instrument_type=row["instrument_type"],
        exchange=row["exchange"],
        ticker=row["ticker"],
        name=row["name"],
        provider_symbols=json.loads(row["provider_symbols"] or "{}"),
    )


def load(conn: Any, instrument_id: str) -> Security:
    row = conn.execute(
        "SELECT * FROM security WHERE instrument_id = ?", (instrument_id,)
    ).fetchone()
    if row is None:
        raise KeyError(f"未登记的标的身份: {instrument_id!r}")
    return _row_to_security(row)


def by_ticker(
    conn: Any, ticker: str, *, instrument_type: str | None = None, exchange: str | None = None
) -> Security:
    """按外部代码查标的。**必须**至少给 instrument_type，否则拒绝。"""
    if instrument_type is None:
        raise AmbiguousInstrument(
            f"ticker={ticker!r} 无法唯一确定标的：必须指定 instrument_type（stock / index）。"
            "裸代码在 A 股会撞车（000001 既是上证指数也是平安银行）。"
        )
    sql = "SELECT * FROM security WHERE ticker = ? AND instrument_type = ?"
    params: list[Any] = [ticker, instrument_type]
    if exchange is not None:
        sql += " AND exchange = ?"
        params.append(exchange)
    rows = conn.execute(sql, params).fetchall()
    if not rows:
        raise KeyError(f"未找到标的: ticker={ticker} type={instrument_type} exchange={exchange}")
    if len(rows) > 1:
        found = [r["instrument_id"] for r in rows]
        raise AmbiguousInstrument(f"ticker={ticker!r} 匹配多个标的: {found}，请指定 exchange")
    return _row_to_security(rows[0])


def index_security(conn: Any) -> Security:
    return load(conn, INDEX_INSTRUMENT_ID)


def log_instrument(conn: Any, security: Security) -> None:
    """确保标的已登记（个股首次出现时调用）。"""
    conn.execute(
        "INSERT OR IGNORE INTO security "
        "(instrument_id, instrument_type, exchange, ticker, name, provider_symbols, created_at) "
        "VALUES (?,?,?,?,?,?, strftime('%Y-%m-%dT%H:%M:%S+08:00','now','+8 hours'))",
        (
            security.instrument_id,
            security.instrument_type,
            security.exchange,
            security.ticker,
            security.name,
            json.dumps(security.provider_symbols, ensure_ascii=False),
        ),
    )
