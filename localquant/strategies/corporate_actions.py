"""Normalize corporate-action evidence without treating provider silence as coverage."""

from datetime import date, time
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
import re
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator
from store.timeutil import MARKET_CLOSE, cutoff_on, parse_ts


def day(value: str) -> str:
    if date.fromisoformat(value).isoformat() != value:
        raise ValueError("日期须为 YYYY-MM-DD")
    return value


class ShareTaxEvidence(BaseModel):
    """Reviewed disclosure of the taxable share distribution and actual acquisition date."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    bonus_shares_per_share: Decimal = Field(ge=0, allow_inf_nan=False)
    reserve_shares_per_share: Decimal = Field(ge=0, allow_inf_nan=False)
    taxable_shares_per_share: Decimal = Field(ge=0, allow_inf_nan=False)
    par_value: Decimal | None = Field(default=None, gt=0, allow_inf_nan=False)
    acquired_date: date | None = None
    basis_available_at: str
    acquisition_available_at: str | None = None
    source_url: str
    review_note: str = Field(min_length=12)

    @model_validator(mode="after")
    def validate_taxable_ratio(self):
        url = urlsplit(self.source_url)
        if url.scheme != "https" or not url.hostname or not (
            url.hostname.endswith(".sse.com.cn") or url.hostname.endswith(".chinaclear.cn")
        ):
            raise ValueError("送转税基需引用交易所或登记结算证据")
        if not self.bonus_shares_per_share <= self.taxable_shares_per_share <= (
            self.bonus_shares_per_share + self.reserve_shares_per_share
        ):
            raise ValueError("送转股份的应税比例与类型不一致")
        if self.taxable_shares_per_share and self.par_value is None:
            raise ValueError("应税送转股份需核实票面金额")
        if (self.acquired_date is None) != (self.acquisition_available_at is None):
            raise ValueError("新股份取得日及其可用时点须成对核验")
        parse_ts(self.basis_available_at)
        if self.acquisition_available_at:
            parse_ts(self.acquisition_available_at)
        return self

    @property
    def taxable_per_original_share(self) -> Decimal:
        return self.taxable_shares_per_share * (self.par_value or Decimal("0"))


class Disclosure(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(pattern=r"^(60|68)[0-9]{4}$")
    ex_date: date
    record_date: date
    announced_date: date
    pay_date: date | None = None
    share_effective_date: date | None = None
    cash_per_share_gross: Decimal = Field(ge=0, allow_inf_nan=False)
    shares_added_per_share: Decimal = Field(gt=-1, allow_inf_nan=False)
    source_url: str
    share_tax: ShareTaxEvidence | None = None

    @model_validator(mode="after")
    def check_evidence(self):
        url = urlsplit(self.source_url)
        if url.scheme != "https" or not url.hostname or not url.hostname.endswith(".sse.com.cn") or not url.path.endswith(".pdf"):
            raise ValueError("请提供上交所原始 PDF 地址")
        if not self.announced_date <= self.record_date < self.ex_date:
            raise ValueError("实施公告、登记日和除权日的顺序不成立")
        if self.cash_per_share_gross and (self.pay_date is None or self.pay_date < self.ex_date):
            raise ValueError("现金分红需要有效的发放日")
        if self.shares_added_per_share and (self.share_effective_date is None or self.share_effective_date < self.ex_date):
            raise ValueError("股数变化需要有效的生效日")
        if not (self.cash_per_share_gross or self.shares_added_per_share):
            raise ValueError("记录须有现金或股数变动")
        if self.share_tax:
            proof = self.share_tax
            if (self.shares_added_per_share <= 0
                    or proof.bonus_shares_per_share + proof.reserve_shares_per_share != self.shares_added_per_share
                    or parse_ts(proof.basis_available_at) > cutoff_on(self.record_date.isoformat(), MARKET_CLOSE)
                    or (proof.acquired_date is not None and (
                        not self.record_date <= proof.acquired_date <= self.share_effective_date
                        or parse_ts(proof.acquisition_available_at).date() < proof.acquired_date
                        or parse_ts(proof.acquisition_available_at) > cutoff_on(self.share_effective_date.isoformat(), time(9, 30))
                    ))):
                raise ValueError("送转税基与已核验股数、取得日期不一致")
        return self


class AbsenceReview(BaseModel):
    """Independent inventory of official disclosures for the entire requested interval."""

    model_config = ConfigDict(extra="forbid")

    code: str = Field(pattern=r"^(60|68)[0-9]{4}$")
    start: date
    end: date
    source_url: str
    scope_note: str = Field(min_length=12)
    expected_ex_dates: list[date] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_scope(self):
        url = urlsplit(self.source_url)
        if (self.start > self.end or url.scheme != "https" or not url.hostname
                or not url.hostname.endswith(".sse.com.cn")):
            raise ValueError("区间复核需要有效区间和上交所来源")
        if len(set(self.expected_ex_dates)) != len(self.expected_ex_dates) or any(
            not self.start <= value <= self.end for value in self.expected_ex_dates
        ):
            raise ValueError("区间复核的除权日重复或超出范围")
        return self


def validate_scope(codes: list[str], start: str, end: str) -> None:
    day(start)
    day(end)
    if start > end or not codes or len(set(codes)) != len(codes) or any(
        not re.fullmatch(r"(60|68)[0-9]{4}", code) for code in codes
    ):
        raise ValueError("请选择有效区间及不重复的沪市股票代码")


def _number(value: str) -> Decimal:
    number = Decimal(value or "0")
    if not number.is_finite() or number < 0:
        raise ValueError("来源金额或送转比例无效")
    return number


def _candidate(row: dict) -> dict:
    return {
        "ex_date": day(row["dividOperateDate"]),
        "record_date": day(row["dividRegistDate"]),
        "implementation_announcement_date": day(row["dividPlanDate"]) if row.get("dividPlanDate") else None,
        "pay_date": day(row["dividPayDate"]) if row["dividPayDate"] else None,
        "share_effective_date": day(row["dividStockMarketDate"]) if row["dividStockMarketDate"] else None,
        "cash_per_share_gross": _number(row["dividCashPsBeforeTax"]),
        "shares_added_per_share": _number(row["dividStocksPs"]) + _number(row["dividReserveToStockPs"]),
        "bonus_shares_per_share": _number(row["dividStocksPs"]),
        "reserve_shares_per_share": _number(row["dividReserveToStockPs"]),
    }


def _matches_disclosure(row: dict, review: Disclosure) -> bool:
    if any(row[key] != getattr(review, key) for key in ("cash_per_share_gross", "shares_added_per_share")):
        return False
    if review.share_tax and any(row[key] != getattr(review.share_tax, key)
                                for key in ("bonus_shares_per_share", "reserve_shares_per_share")):
        return False
    expected_dates = {"record_date": review.record_date, "pay_date": review.pay_date,
                      "share_effective_date": review.share_effective_date,
                      "implementation_announcement_date": review.announced_date}
    return all(row[key] == value.isoformat() for key, value in expected_dates.items() if value is not None)


def freeze_actions(codes: list[str], start: str, end: str, observed_at: str, raw: dict,
                   disclosures: list[Disclosure] | None = None, absence_reviews: list[AbsenceReview] | None = None,
                   *, provider_version: str | None = None) -> dict:
    validate_scope(codes, start, end)
    reviews = {}
    for item in disclosures or []:
        key = item.code, str(item.ex_date)
        if key in reviews or item.code not in codes or not start <= key[1] <= end:
            raise ValueError("披露复核有重复或超出冻结范围")
        reviews[key] = item
    absence = {}
    for item in absence_reviews or []:
        if (item.code not in codes or item.code in absence or item.start.isoformat() != start
                or item.end.isoformat() != end):
                raise ValueError("来源区间复核须唯一且与冻结区间完全一致")
        absence[item.code] = item.model_dump(mode="json")
    stocks = {}
    for code in codes:
        source = raw[code]
        issues = []
        events: dict[str, list] = {}
        sources = source["dividends"]
        for year in range(int(start[:4]), int(end[:4]) + 1):
            result = sources.get(str(year), {})
            if result.get("error_code") != "0":
                issues.append({"check": "dividend_query_unavailable", "year": year})
                continue
            for row in result["rows"]:
                try:
                    if row["code"] != f"sh.{code}" or day(row["dividOperateDate"])[:4] != str(year):
                        raise ValueError("来源股票或除权年度不符")
                    if start <= row["dividOperateDate"] <= end:
                        details = _candidate(row)
                        rows = events.setdefault(details["ex_date"], [])
                        if details not in rows:
                            rows.append(details)
                except (KeyError, TypeError, ValueError, InvalidOperation):
                    issues.append({"check": "invalid_dividend_row", "year": year})
        factor_days = set()
        factors = source["factors"]
        if factors["error_code"] != "0":
            issues.append({"check": "factor_query_unavailable"})
        else:
            for row in factors["rows"]:
                try:
                    ex_date = day(row["dividOperateDate"])
                    if row["code"] != f"sh.{code}" or not start <= ex_date <= end:
                        raise ValueError("复权因子超出范围")
                    factor_days.add(ex_date)
                except (KeyError, TypeError, ValueError):
                    issues.append({"check": "invalid_factor_row"})

        verified, unverified = [], []
        review_dates = {ex for stock, ex in reviews if stock == code}
        for ex_date in sorted(set(events) | factor_days | review_dates):
            candidates = events.get(ex_date, [])
            review = reviews.get((code, ex_date))
            if len(candidates) > 1 or (factors["error_code"] == "0" and bool(candidates) != (ex_date in factor_days)):
                issues.append({"check": "source_disagreement", "ex_date": ex_date})
            review_dump = review.model_dump(mode="json") if review else None
            if review:
                if len(candidates) == 1 and ex_date in factor_days and _matches_disclosure(candidates[0], review):
                    verified.append({**review_dump, "announcement_precision": "day", "historical_available_at": None})
                    continue
                issues.append({"check": "disclosure_disagreement", "ex_date": ex_date})
            unverified.append({
                "ex_date": ex_date, "provider_candidates": [
                    {key: str(value) if isinstance(value, Decimal) else value for key, value in row.items()}
                    for row in candidates
                ], "disclosure": review_dump,
            })
        absence_review = absence.get(code)
        complete = False
        if absence_review:
            expected_dates = set(absence_review["expected_ex_dates"])
            if expected_dates != (set(events) | factor_days | review_dates):
                issues.append({"check": "coverage_disagreement"})
            complete = not issues and expected_dates == {item["ex_date"] for item in verified}
        if any(issue["check"].endswith("disagreement") for issue in issues):
            status = "conflict"
        elif verified or unverified:
            status = "events_found"
        else:
            status = "verified_none" if complete else "unknown"
        stocks[code] = {"status": status, "coverage_complete": complete, "verified_events": verified,
                        "unverified_events": unverified, "issues": issues, "absence_review": absence_review}
    evidence = {"schema_version": 1, "provider": "baostock", "start": start, "end": end,
                "provider_version": provider_version, "observed_at": observed_at, "stocks": stocks, "raw": raw}
    payload = json.dumps(evidence, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return {**evidence, "sha256": sha256(payload.encode("utf-8")).hexdigest()}
