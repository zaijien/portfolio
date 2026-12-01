"""Company actions for price research with separate cash, claims and settled shares."""

from dataclasses import dataclass, field
from decimal import Decimal
from hashlib import sha256
import json

from store.timeutil import MARKET_CLOSE, PUBLICATION_DAY_END, cutoff_on, parse_ts
from strategies.corporate_actions import Disclosure
from strategies.dividend_tax import DividendTax, POLICY


def fingerprint(value: dict) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return sha256(payload.encode("utf-8")).hexdigest()


def read_action_evidence(bundle: dict, codes: list[str], start: str, end: str) -> tuple[list[Disclosure], list[dict]]:
    content = {key: value for key, value in bundle.items() if key != "sha256"}
    if bundle.get("schema_version") != 1 or bundle.get("sha256") != fingerprint(content):
        raise ValueError("公司行为证据版本或指纹不符")
    if not bundle["start"] <= start <= end <= bundle["end"]:
        return [], [{"check": "action_window_uncovered", "start": start, "end": end}]
    actions, issues = [], []
    for code in sorted(codes):
        row = bundle["stocks"].get(code, {})
        if row.get("status") == "conflict" or not row.get("coverage_complete"):
            issues.append({"check": "action_coverage_unverified", "code": code, "status": row.get("status", "unknown")})
        for record in row.get("verified_events", []):
            facts = {key: value for key, value in record.items() if key in Disclosure.model_fields}
            action = Disclosure.model_validate(facts)
            if action.code != code:
                raise ValueError("公司行为证券与证据分组不一致")
            if not start <= action.ex_date.isoformat() <= end:
                continue
            announced = action.announced_date.isoformat()
            cutoff = cutoff_on(action.record_date.isoformat(), MARKET_CLOSE)
            raw_time = record.get("historical_available_at")
            try:
                available = (parse_ts(raw_time) if raw_time is not None else
                             cutoff_on(announced, PUBLICATION_DAY_END) if record.get("announcement_precision") == "day"
                             else None)
            except (TypeError, ValueError):
                available = None
            if available is None or available.date() < action.announced_date:
                issues.append({"check": "action_availability_unverified", "code": code,
                               "ex_date": action.ex_date.isoformat()})
            elif available > cutoff:
                issues.append({"check": "action_available_after_record_cutoff", "code": code,
                               "ex_date": action.ex_date.isoformat(), "available_at": available.isoformat(),
                               "record_cutoff": cutoff.isoformat()})
            else:
                actions.append(action)
    return actions, issues


def total_return_index(sessions: list[str], bars: dict, actions: list[Disclosure]) -> dict[str, float]:
    ex_dates = {}
    for action in actions:
        if action.announced_date >= action.ex_date:
            raise ValueError("公司行为可见时间晚于收益调整所需时点")
        key = action.ex_date.isoformat()
        if key in ex_dates:
            raise ValueError("单证券同日公司行为需先合并核验")
        ex_dates[key] = action
    prior = None
    index = 1.0
    marks = {}
    for session in sessions:
        bar = bars.get(session)
        action = ex_dates.get(session)
        if bar is None:
            if action:
                raise ValueError("除权日缺少收益调整所需行情")
            continue
        if prior is not None:
            cash = float(action.cash_per_share_gross) if action else 0.0
            shares = 1 + (float(action.shares_added_per_share) if action else 0.0)
            index *= (bar.close * shares + cash) / prior
        elif action:
            raise ValueError("公司行为收益调整缺少前收盘价")
        marks[session] = index
        prior = bar.close
    return marks


@dataclass
class Claim:
    action: Disclosure
    cash: Decimal
    shares: int
    active: bool = False
    cash_paid: bool = False
    shares_posted: bool = False


@dataclass
class Portfolio:
    cash: float
    positions: dict[str, int] = field(default_factory=dict)
    claims: list[Claim] = field(default_factory=list)
    records: list[dict] = field(default_factory=list)
    tax_policy: str = "gross"
    dividend_tax: DividendTax = field(default_factory=DividendTax)
    tax_debt: float = 0.0
    tax_paid: float = 0.0

    def credit(self, amount: float) -> None:
        self.cash += amount
        paid = min(max(self.cash, 0), self.tax_debt)
        self.cash -= paid
        self.tax_debt -= paid
        self.tax_paid += paid

    def register_buy(self, code: str, day: str, quantity: int) -> None:
        if self.tax_policy == POLICY:
            self.dividend_tax.buy(code, day, quantity)

    def register_sale(self, code: str, day: str, quantity: int) -> float:
        if self.tax_policy != POLICY:
            return 0.0
        tax = float(self.dividend_tax.sell(code, day, quantity))
        self.tax_debt += tax
        self.credit(0)
        return tax

    def pending_shares(self, code: str) -> int:
        return sum(claim.shares for claim in self.claims
                   if claim.action.code == code and claim.active and not claim.shares_posted)

    def open_session(self, day: str) -> None:
        for claim in self.claims:
            action = claim.action
            if not claim.active and action.ex_date.isoformat() <= day:
                claim.active = True
                self.records.append({"date": day, "code": action.code, "type": "ex_date",
                                     "cash_receivable": str(claim.cash), "pending_shares": claim.shares})
            if claim.active and claim.shares and not claim.shares_posted and action.share_effective_date.isoformat() <= day:
                if self.tax_policy == POLICY:
                    if claim.shares < 0:
                        raise ValueError("缩股的持股批次税务归属待核")
                    proof = action.share_tax
                    self.dividend_tax.deliver_shares(action.code, claim.shares,
                                                    proof.acquired_date.isoformat() if proof and proof.acquired_date else None, day)
                self.positions[action.code] = self.positions.get(action.code, 0) + claim.shares
                claim.shares_posted = True
                self.records.append({"date": day, "code": action.code, "type": "share_delivery", "shares": claim.shares})

    def close_session(self, day: str, actions: list[Disclosure]) -> None:
        for claim in self.claims:
            action = claim.action
            if claim.active and claim.cash and not claim.cash_paid and action.pay_date.isoformat() <= day:
                self.credit(float(claim.cash))
                claim.cash_paid = True
                self.records.append({"date": day, "code": action.code, "type": "cash_delivery", "cash": str(claim.cash),
                                     "gross_dividend": str(claim.cash), "tax_policy": self.tax_policy})
        for action in actions:
            if action.record_date.isoformat() != day or not (quantity := self.positions.get(action.code, 0)):
                continue
            shares = quantity * action.shares_added_per_share
            if shares != shares.to_integral_value() or (shares < 0 and action.share_effective_date != action.ex_date):
                raise ValueError("碎股或延后缩股缺少可复核处理规则")
            cash = quantity * action.cash_per_share_gross
            if self.tax_policy == POLICY:
                stock_taxable = action.share_tax.taxable_per_original_share if action.share_tax else Decimal("0")
                self.dividend_tax.entitlement(action.code, quantity, action.cash_per_share_gross, stock_taxable)
                if shares and not action.share_tax:
                    self.dividend_tax.limitations.add("share_distribution_tax_basis_unverified")
                    self.dividend_tax.unknown_share_events.append({"code": action.code, "record_date": day,
                        "original_quantity": quantity, "shares": int(shares), "source_url": action.source_url})
                if shares and (not action.share_tax or action.share_tax.acquired_date is None):
                    self.dividend_tax.limitations.add("share_acquisition_date_unverified")
            self.claims.append(Claim(action, cash, int(shares)))
            self.records.append({"date": day, "code": action.code, "type": "entitlement", "eligible_shares": quantity})

    def marks(self, closes: dict[str, float]) -> dict:
        receivable = sum(float(claim.cash) for claim in self.claims if claim.active and not claim.cash_paid)
        pending = sum(claim.shares * closes[claim.action.code] for claim in self.claims
                      if claim.active and claim.shares and not claim.shares_posted)
        deployed = self.cash - self.tax_debt + sum(quantity * closes[code]
                                   for code, quantity in self.positions.items() if quantity)
        value = deployed + receivable + pending
        return {"cash": self.cash, "cash_receivable": receivable, "pending_share_value": pending,
                "positions": dict(self.positions), "deployable_value": deployed, "value": value,
                **({"dividend_tax_paid": self.tax_paid, "dividend_tax_payable": self.tax_debt}
                   if self.tax_policy == POLICY else {})}
