"""Deterministic, point-in-time market, industry and theme sentiment."""

from datetime import date
from math import prod
from statistics import median
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from store.timeutil import FORWARD_CUTOFF, MARKET_CLOSE, parse_ts

MIN_COVERAGE = 0.95
MIN_MEMBERS = 5
TREND_SESSIONS = 5
TURNOVER_SESSIONS = 20
CUTOFF_HOUR = FORWARD_CUTOFF.hour
MARKET_CLOSED_HOUR = MARKET_CLOSE.hour


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, str_strip_whitespace=True)


class Group(Contract):
    id: str = Field(pattern=r"^[A-Za-z0-9._-]{1,64}$")
    label: str = Field(min_length=1, max_length=60)
    kind: Literal["market", "industry", "theme"]
    codes: list[str] = Field(min_length=1)
    membership_source: str = Field(min_length=1)
    membership_known_at: str
    effective_from: date
    effective_until: date | None = None


class Quote(Contract):
    change: float | None = Field(default=None, gt=-1)
    amount_cny: float | None = Field(default=None, ge=0)
    suspended: bool = False
    open_price: float | None = Field(default=None, gt=0)
    close_price: float | None = Field(default=None, gt=0)
    reference_close: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    risk_warning: bool | None = None

    @model_validator(mode="after")
    def validate_quote(self):
        if self.suspended:
            if self.change is not None or self.amount_cny not in (None, 0):
                raise ValueError("全天停牌记录不可附带涨跌幅或非零成交额")
        elif self.change is None or self.amount_cny is None:
            raise ValueError("行情必须包含涨跌幅和成交额；缺失股票需省略该行情行")
        return self


class DailyInput(Contract):
    trade_date: date
    market: Literal["SSE"]
    quote_source: str = Field(min_length=1)
    quote_observed_at: str
    benchmark: str = Field(min_length=1)
    benchmark_change: float = Field(gt=-1)
    benchmark_close: float | None = Field(default=None, gt=0)
    membership_basis: Literal["point_in_time", "current_roster_preview"] = "point_in_time"
    groups: list[Group] = Field(min_length=1, max_length=80)
    quotes: dict[str, Quote]

    @model_validator(mode="after")
    def validate_timing_and_membership(self):
        observed = parse_ts(self.quote_observed_at)
        if self.membership_basis == "point_in_time":
            if observed.date() != self.trade_date or observed.hour < MARKET_CLOSED_HOUR:
                raise ValueError("收盘行情时间必须落在本交易日收盘后")
        elif observed.date() < self.trade_date:
            raise ValueError("历史行情的实收时间不能早于交易日")
        if len({group.id for group in self.groups}) != len(self.groups):
            raise ValueError("板块编号重复")
        for group in self.groups:
            if self.membership_basis == "point_in_time" and (not group.effective_from <= self.trade_date or (
                group.effective_until and self.trade_date >= group.effective_until
            )):
                raise ValueError(f"{group.id} 成分在该交易日尚未生效或已失效")
            if parse_ts(group.membership_known_at) > observed:
                raise ValueError(f"{group.id} 成分信息晚于行情截面")
            if len(set(group.codes)) != len(group.codes):
                raise ValueError(f"{group.id} 成分代码重复")
        codes = set(self.quotes) | {code for group in self.groups for code in group.codes}
        if any(len(code) != 6 or not code.isascii() or not code.isdigit()
               or not code.startswith(("60", "68")) for code in codes):
            raise ValueError("首版只纳入上交所六位 A 股代码，跨市场主题需标为沪市子集")
        return self


def _participation(quote_day: DailyInput, codes: list[str]) -> dict:
    suspended = [code for code in codes if code in quote_day.quotes and quote_day.quotes[code].suspended]
    missing = [code for code in codes if code not in quote_day.quotes]
    rows = [quote_day.quotes[code] for code in codes if code in quote_day.quotes and code not in suspended]
    expected = len(codes) - len(suspended)
    covered = len(rows) / expected if expected else 0.0
    return {
        "eligible": expected, "observed": len(rows), "coverage": covered,
        "up": sum(row.change > 0 for row in rows), "down": sum(row.change < 0 for row in rows),
        "flat": sum(row.change == 0 for row in rows), "turnover_cny": sum(row.amount_cny for row in rows),
        "equal_weight_return": sum(row.change for row in rows) / len(rows) if rows else None,
        "missing_codes": sorted(missing), "suspended_codes": sorted(suspended),
        "usable": len(rows) >= MIN_MEMBERS and covered >= MIN_COVERAGE,
    }


def compute_groups(today: DailyInput, history: list[DailyInput]) -> dict:
    """Apply the same point-in-time membership to each day's verified cross section."""
    history = sorted(history, key=lambda row: row.trade_date)
    if len({row.trade_date for row in history}) != len(history) or any(
        row.trade_date >= today.trade_date or (row.market, row.benchmark, row.quote_source, row.membership_basis)
        != (today.market, today.benchmark, today.quote_source, today.membership_basis) for row in history
    ):
        raise ValueError("预热数据必须早于当日、日期唯一且行情来源和基准口径一致")
    results = {}
    for group in today.groups:
        current = _participation(today, group.codes)
        historic = []
        for row in history[-TURNOVER_SESSIONS:]:
            old = next((item for item in row.groups if item.id == group.id), None)
            same_members = old and (old.kind, old.membership_source, set(old.codes)) == (
                group.kind, group.membership_source, set(group.codes),
            )
            previous = _participation(row, old.codes) if same_members else None
            historic.append((row, previous))
        relative = None
        recent = historic[-(TREND_SESSIONS - 1):]
        if current["usable"] and len(recent) == TREND_SESSIONS - 1 and all(
            stats and stats["usable"] for _, stats in recent
        ):
            group_path = [stats["equal_weight_return"] for _, stats in recent] + [current["equal_weight_return"]]
            market_path = [row.benchmark_change for row, _ in recent] + [today.benchmark_change]
            relative = prod(1 + value for value in group_path) - prod(1 + value for value in market_path)
        breadth = (current["up"] - current["down"]) / current["observed"] if current["observed"] else None
        turnover_ratio = score = None
        valid = [stats["turnover_cny"] for _, stats in historic if stats and stats["usable"]]
        if current["usable"] and len(valid) == TURNOVER_SESSIONS and (reference := median(valid)) > 0:
            turnover_ratio = current["turnover_cny"] / reference
            score = max(-1, min(1, breadth * max(0.5, min(1.5, turnover_ratio))))
        results[group.id] = {
            "label": group.label, "kind": group.kind, "membership_source": group.membership_source,
            **current, "breadth": breadth, "relative_strength_5d": relative,
            "turnover_ratio": turnover_ratio, "sentiment": score, "qualified_history": len(valid),
        }
    return results
