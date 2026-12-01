"""Retirement evidence and conservative accounting for unresolved securities."""

from dataclasses import dataclass, field
from datetime import date, time
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from store.timeutil import MARKET_CLOSE, cutoff_on, parse_ts
from strategies.dividend_tax import POLICY


class RetirementEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    code: str = Field(pattern=r"^(60|68)[0-9]{4}$")
    kind: Literal["delisting_started", "last_trading_day", "delisted", "cash_settlement", "security_conversion", "sale_rule"]
    effective_date: date
    available_at: str
    source_url: str = Field(pattern=r"^https://")
    evidence_id: str = Field(min_length=1)
    cash_per_share: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    converted_code: str | None = None
    conversion_ratio: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    sale_limit: float | None = Field(default=None, gt=0, le=1, allow_inf_nan=False)

    @model_validator(mode="after")
    def validate_evidence(self):
        parse_ts(self.available_at)
        if self.kind == "cash_settlement" and self.cash_per_share is None:
            raise ValueError("现金结算缺少可核对的每股金额")
        if self.kind == "security_conversion" and (not self.converted_code or self.conversion_ratio is None):
            raise ValueError("证券转换缺少标识或比例")
        if self.kind == "sale_rule" and self.sale_limit is None:
            raise ValueError("整理期卖出规则缺少经核验的涨跌幅")
        return self


def parse_events(rows: list[dict], codes: list[str]) -> list[RetirementEvent]:
    events = [RetirementEvent.model_validate(row) for row in rows]
    keys = [(event.code, event.kind, event.effective_date) for event in events]
    if len(keys) != len(set(keys)) or any(event.code not in codes for event in events):
        raise ValueError("退市事件重复或证券不属于冻结范围")
    return sorted(events, key=lambda event: (event.effective_date, event.kind, event.code))


@dataclass
class RetirementLedger:
    events: list[RetirementEvent]
    settled: set[str] = field(default_factory=set)
    converted: list[dict] = field(default_factory=list)
    records: list[dict] = field(default_factory=list)

    def visible(self, code: str, day: str, cutoff: time) -> list[RetirementEvent]:
        return [event for event in self.events if event.code == code
                and event.effective_date.isoformat() <= day
                and parse_ts(event.available_at) <= cutoff_on(day, cutoff)]

    def order_rule(self, code: str, day: str, side: str) -> tuple[str | None, float | None]:
        events = self.visible(code, day, time(9, 30))
        if any(event.kind == "delisted" for event in events) or code in self.settled:
            return "security_delisted", None
        if any(event.kind == "last_trading_day" and event.effective_date.isoformat() < day for event in events):
            return "retirement_trading_ended", None
        if any(event.kind == "delisting_started" for event in events):
            if side == "buy":
                return "delisting_purchase_not_supported", None
            rule = next((event for event in events if event.kind == "sale_rule"
                         and event.effective_date.isoformat() == day), None)
            return (None, rule.sale_limit) if rule else ("delisting_sale_rule_unverified", None)
        return None, None

    def close_session(self, day: str, portfolio) -> None:
        for code, quantity in list(portfolio.positions.items()):
            if not quantity or code in self.settled:
                continue
            events = self.visible(code, day, MARKET_CLOSE)
            if not any(event.kind == "delisted" for event in events):
                continue
            terminal = [event for event in events if event.kind in ("cash_settlement", "security_conversion")]
            if len(terminal) > 1:
                raise ValueError("同一退市持仓存在多个最终结算依据")
            if not terminal:
                continue
            event = terminal[0]
            record = {"date": day, "code": code, "quantity": quantity, "type": event.kind,
                      "effective_date": event.effective_date.isoformat(), "available_at": event.available_at,
                      "source_url": event.source_url, "evidence_id": event.evidence_id}
            if event.kind == "cash_settlement":
                cash = quantity * event.cash_per_share
                portfolio.credit(cash)
                record["cash"] = cash
            else:
                record.update(converted_code=event.converted_code, converted_quantity=quantity * event.conversion_ratio)
                self.converted.append(record.copy())
            portfolio.positions[code] = 0
            if portfolio.tax_policy == POLICY:
                portfolio.dividend_tax.limitations.add("retirement_tax_treatment_unverified")
                portfolio.dividend_tax.lots.pop(code, None)
            self.settled.add(code)
            self.records.append(record)

    def unresolved(self, day: str, positions: dict) -> list[str]:
        return sorted(code for code, quantity in positions.items() if quantity and any(
            event.kind == "delisted" or (event.kind == "last_trading_day" and event.effective_date.isoformat() < day)
            for event in self.visible(code, day, MARKET_CLOSE)))
