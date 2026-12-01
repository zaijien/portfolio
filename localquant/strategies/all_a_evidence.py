"""Reviewed inputs for the three-exchange daily momentum benchmark."""

from datetime import date, time
from decimal import Decimal
from hashlib import sha256
import re
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from store.timeutil import MARKET_CLOSE, cutoff_on, parse_ts


def canonical_day(value: str) -> str:
    if date.fromisoformat(value).isoformat() != value:
        raise ValueError("日期须为 YYYY-MM-DD")
    return value


Day = Annotated[str, AfterValidator(canonical_day)]
Exchange = Literal["SSE", "SZSE", "BSE"]
EXCHANGES = ("SSE", "SZSE", "BSE")
BOARDS = {"SSE": {"main", "star"}, "SZSE": {"main", "chinext"}, "BSE": {"bse"}}
CODES = {"SSE": r"(?:60|68)[0-9]{4}", "SZSE": r"(?:00|30)[0-9]{4}", "BSE": r"(?:[48][0-9]{5}|920[0-9]{3})"}
OPEN = time(9, 30)
OPEN_AUCTION = time(9, 25)
LOOKBACK = 60
REBALANCE = 20
DECISION_CUTOFF_PATTERN = r"^(?:1[5-9]|2[0-3]):[0-5][0-9]$"


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


class Evidence(Record):
    source_url: str = Field(pattern=r"^https://[^/ ]+")
    source_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    available_at: str
    fetched_at: str

    @model_validator(mode="after")
    def valid_times(self):
        if parse_ts(self.available_at) > parse_ts(self.fetched_at):
            raise ValueError("证据可用时间晚于采集时间")
        return self

    def visible(self, session: str, cutoff: time = MARKET_CLOSE) -> bool:
        return parse_ts(self.available_at) <= cutoff_on(session, cutoff)


class CalendarEvidence(Record):
    start: Day
    end: Day
    sessions: list[Day] = Field(min_length=1)
    evidence: Evidence
    observed_source: str | None = None
    observed_dates_sha256: str | None = None

    @model_validator(mode="after")
    def valid_span(self):
        if self.sessions != sorted(set(self.sessions)) or not self.start <= self.sessions[0] <= self.sessions[-1] <= self.end:
            raise ValueError("日历区间或交易日次序无效")
        if self.observed_source or self.observed_dates_sha256:
            expected = sha256("\n".join(self.sessions).encode("utf-8")).hexdigest()
            if not self.observed_source or self.observed_dates_sha256 != expected:
                raise ValueError("日历会话与指数实测日期指纹不一致")
        return self


class Security(Record):
    exchange: Exchange
    board: Literal["main", "star", "chinext", "bse"]
    code: str = Field(pattern=r"^[0-9]{6}$")
    list_date: Day
    delist_date: Day | None = None
    name: str = Field(min_length=1)
    identity: Evidence
    aliases: list["HistoricalCode"] = Field(default_factory=list)
    bse_quote_code: "HistoricalCode | None" = None
    names: list["HistoricalName"] = Field(default_factory=list)
    retirement_start: "DatedFact | None" = None
    last_trading_day: "DatedFact | None" = None
    retirement: Evidence | None = None

    @model_validator(mode="after")
    def validate_identity(self):
        if self.board not in BOARDS[self.exchange] or (self.delist_date and self.delist_date < self.list_date):
            raise ValueError("板块或上市区间无效")
        if not re.fullmatch(CODES[self.exchange], self.code) or any(
                not re.fullmatch(CODES[self.exchange], alias.code) or alias.effective < self.list_date for alias in self.aliases):
            raise ValueError("证券代码与 A 股市场不一致")
        if len({alias.effective for alias in self.aliases}) != len(self.aliases):
            raise ValueError("历史代码切换日期重复")
        if self.bse_quote_code and (self.exchange != "BSE" or self.bse_quote_code.code not in
                                    {self.code, *(alias.code for alias in self.aliases)} or
                                    urlsplit(self.bse_quote_code.evidence.source_url).hostname not in ("www.bse.cn", "bse.cn")):
            raise ValueError("北交所行情代码映射须关联证券历史和交易所证据")
        if self.delist_date and self.retirement is None:
            raise ValueError("摘牌日期缺少独立证据")
        milestones = [self.list_date, *(fact.effective for fact in (self.retirement_start, self.last_trading_day)
                                       if fact), *([self.delist_date] if self.delist_date else [])]
        if milestones != sorted(milestones):
            raise ValueError("退市整理、最后交易和摘牌的日期次序无效")
        return self

    @property
    def security_id(self) -> str:
        return f"{self.exchange}:{self.code}@{self.list_date}"

    def delisted(self, session: str, cutoff: time = MARKET_CLOSE) -> bool:
        return bool(self.delist_date and self.delist_date <= session and self.retirement.visible(session, cutoff))

    def trading_ended(self, session: str, cutoff: time = MARKET_CLOSE) -> bool:
        last = self.last_trading_day
        return self.delisted(session, cutoff) or bool(last and last.effective < session and last.evidence.visible(session, cutoff))

    def in_retirement(self, session: str, cutoff: time) -> bool:
        start = self.retirement_start
        return bool(start and start.effective <= session and start.evidence.visible(session, cutoff))


class DatedFact(Record):
    effective: Day
    evidence: Evidence


class HistoricalName(DatedFact):
    name: str = Field(min_length=1)


class HistoricalCode(DatedFact):
    code: str = Field(pattern=r"^[0-9]{6}$")


class Roster(Record):
    securities: list[str]
    evidence: Evidence

    @model_validator(mode="after")
    def no_duplicate_security(self):
        if len(set(self.securities)) != len(self.securities):
            raise ValueError("同一历史名单存在重复证券")
        return self


class TradingStatus(Record):
    suspended: bool
    risk_warning: bool | None
    evidence: Evidence


class Quote(Record):
    open: float = Field(gt=0)
    high: float = Field(gt=0)
    low: float = Field(gt=0)
    close: float = Field(gt=0)
    volume: float = Field(ge=0)
    evidence: Evidence
    capture: dict | None = None

    @model_validator(mode="after")
    def valid_ohlc(self):
        if self.low > min(self.open, self.close) or self.high < max(self.open, self.close):
            raise ValueError("日线高低价与开收盘不一致")
        return self

    def visible(self, session: str, cutoff: time = MARKET_CLOSE) -> bool:
        return closing_evidence_visible(self.evidence, session, cutoff)


def closing_evidence_visible(evidence: Evidence, session: str, cutoff: time) -> bool:
    stamp = parse_ts(evidence.available_at)
    return cutoff_on(session, MARKET_CLOSE) <= stamp <= cutoff_on(session, cutoff)


class OpeningEvidence(Record):
    status: Literal["open", "suspended", "no_liquidity", "retired"]
    open_price: float | None = Field(default=None, gt=0)
    reference_close: float | None = Field(default=None, gt=0)
    limit_mode: Literal["bounded", "unbounded"] = "bounded"
    buy_limit: float | None = Field(default=None, gt=0, le=1)
    sell_limit: float | None = Field(default=None, gt=0, le=1)
    min_buy: int = Field(default=1, ge=1)
    step: int = Field(default=1, ge=1)
    max_quantity: int = Field(default=1, ge=1)
    evidence: Evidence
    rule: Evidence | None = None

    @model_validator(mode="after")
    def covered_open(self):
        if self.status == "open":
            if self.open_price is None or self.rule is None or self.max_quantity < self.min_buy:
                raise ValueError("开盘资料缺少实际价格或经核验的交易规则")
            if self.limit_mode == "bounded" and None in (self.reference_close, self.buy_limit, self.sell_limit):
                raise ValueError("有涨跌幅限制的开盘资料须包含参考价和买卖限制")
            if self.limit_mode == "unbounded" and (self.buy_limit is not None or self.sell_limit is not None):
                raise ValueError("无涨跌幅规则与已填写的涨跌幅冲突")
        return self

    def visible(self, session: str) -> bool:
        stamp = parse_ts(self.evidence.available_at)
        return stamp <= cutoff_on(session, OPEN) and (
            self.status != "open" or stamp >= cutoff_on(session, OPEN_AUCTION))


class ActionCoverage(Record):
    start: Day
    end: Day
    evidence: Evidence

    @model_validator(mode="after")
    def valid_span(self):
        if self.end < self.start:
            raise ValueError("公司行为核验区间无效")
        return self


class CorporateAction(Record):
    code: str
    record_date: date
    ex_date: date
    pay_date: date | None = None
    share_effective_date: date | None = None
    cash_per_share_gross: Annotated[Decimal, Field(ge=0)]
    shares_added_per_share: Annotated[Decimal, Field(ge=0)]
    evidence: Evidence
    share_tax: None = None

    @property
    def source_url(self):
        return self.evidence.source_url

    @property
    def announced_date(self):
        return parse_ts(self.evidence.available_at).date()

    @model_validator(mode="after")
    def valid_action(self):
        if not self.record_date < self.ex_date or not self.evidence.visible(self.record_date.isoformat()):
            raise ValueError("公司行为晚于权益登记截止，或日期次序错误")
        if self.cash_per_share_gross and (self.pay_date is None or self.pay_date < self.ex_date):
            raise ValueError("现金分红缺有效到账日期")
        if self.shares_added_per_share and (self.share_effective_date is None or self.share_effective_date < self.ex_date):
            raise ValueError("送转股份缺有效交付日期")
        return self


class Settlement(Record):
    effective: Day
    cash_per_share: float = Field(ge=0)
    evidence: Evidence


class SecurityConversion(Record):
    effective: Day
    target_security: str
    shares_per_share: Decimal = Field(gt=0)
    evidence: Evidence


class EvidenceSet(Record):
    scope: Literal["sample", "full_market"]
    coverage_review: dict[Exchange, ActionCoverage] = Field(default_factory=dict)
    calendars: dict[Exchange, CalendarEvidence] = Field(default_factory=dict)
    securities: dict[str, Security]
    rosters: dict[Exchange, dict[Day, Roster]]
    statuses: dict[str, dict[Day, TradingStatus]]
    quotes: dict[str, dict[Day, Quote]]
    quote_requests: dict[str, dict[Day, Evidence]] = Field(default_factory=dict)
    openings: dict[str, dict[Day, OpeningEvidence]]
    action_coverage: dict[str, ActionCoverage]
    actions: list[CorporateAction]
    settlements: dict[str, Settlement] = Field(default_factory=dict)
    conversions: dict[str, SecurityConversion] = Field(default_factory=dict)

    @model_validator(mode="after")
    def tie_rows_to_identity(self):
        if any(key != row.security_id for key, row in self.securities.items()):
            raise ValueError("证券主档标识与市场、代码或上市日不符")
        for rows in (self.statuses, self.quotes, self.quote_requests, self.openings, self.action_coverage,
                     self.settlements, self.conversions):
            if rows.keys() - self.securities.keys():
                raise ValueError("资料引用了主档未登记的证券")
        if any(action.code not in self.securities for action in self.actions):
            raise ValueError("公司行为引用了主档未登记的证券")
        for origin, conversion in self.conversions.items():
            security = self.securities[origin]
            if (origin in self.settlements or origin == conversion.target_security
                    or conversion.target_security not in self.securities or not security.delist_date
                    or conversion.effective < security.delist_date):
                raise ValueError("退市证券转换的来源、去向、时点或结算类型冲突")
        return self


class BenchmarkRequest(Record):
    start: Day
    end: Day
    initial_cash: float = Field(default=100_000, ge=1000, le=100_000_000)
    exclude_st: bool = True
    decision_cutoff: str = Field(default="15:00", pattern=DECISION_CUTOFF_PATTERN)

    @property
    def cutoff_time(self) -> time:
        return time.fromisoformat(self.decision_cutoff)

    @model_validator(mode="after")
    def valid_interval(self):
        if self.start >= self.end:
            raise ValueError("回测结束日须晚于开始日")
        return self


def roster_members(data: EvidenceSet, session: str, issues: list, cutoff: time = MARKET_CLOSE) -> set[str]:
    members = set()
    for exchange in EXCHANGES:
        roster = data.rosters.get(exchange, {}).get(session)
        if roster is None or not roster.evidence.visible(session, cutoff) or not roster.securities:
            issues.append({"check": "roster_unavailable", "market": exchange, "date": session})
            continue
        codes = set()
        for key in roster.securities:
            identity = data.securities.get(key)
            active_code = None
            if identity:
                aliases = [row for row in identity.aliases if row.effective <= session and row.evidence.visible(session, cutoff)]
                active_code = max(aliases, key=lambda row: row.effective).code if aliases else identity.code
            if (identity is None or identity.exchange != exchange or active_code in codes
                    or identity.list_date > session or not identity.identity.visible(session, cutoff)
                    or identity.delisted(session, cutoff)):
                issues.append({"check": "roster_identity_unverified", "market": exchange, "date": session, "security": key})
                continue
            codes.add(active_code)
            members.add(key)
    return members


def eligible(data: EvidenceSet, members: set[str], session: str, earlier: str, exclude_st: bool,
             cutoff: time = MARKET_CLOSE) -> tuple[set[str], dict, list]:
    candidates, exclusions, issues = set(), {}, []
    for key in sorted(members):
        status = data.statuses.get(key, {}).get(session)
        if data.securities[key].trading_ended(session, cutoff):
            exclusions[key] = "retirement_trading_ended"
        elif data.securities[key].list_date > earlier:
            exclusions[key] = "insufficient_listing_history"
        elif status is None or not status.evidence.visible(session, cutoff):
            issues.append({"check": "trading_status_unverified", "security": key, "date": session})
        elif status.suspended:
            exclusions[key] = "confirmed_suspension"
        elif exclude_st and status.risk_warning is None:
            issues.append({"check": "risk_warning_unverified", "security": key, "date": session})
        elif exclude_st and status.risk_warning:
            exclusions[key] = "risk_warning"
        else:
            quotes = data.quotes.get(key, {})
            if any(day not in quotes or not quotes[day].visible(day, cutoff) or not quotes[day].volume
                   for day in (earlier, session)):
                historical_status = data.statuses.get(key, {}).get(earlier)
                if (historical_status and historical_status.suspended and historical_status.evidence.visible(earlier, cutoff)
                        and session in quotes and quotes[session].visible(session, cutoff) and quotes[session].volume):
                    exclusions[key] = "confirmed_suspension_at_lookback_endpoint"
                else:
                    issues.append({"check": "ranking_quote_unverified", "security": key, "date": session, "lookback": earlier})
            else:
                candidates.add(key)
    return candidates, exclusions, issues
