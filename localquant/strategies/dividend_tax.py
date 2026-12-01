"""FIFO cash-dividend tax for an illustrative mainland individual account."""

from calendar import monthrange
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

POLICY = "individual_cash_dividend"
SOURCE_URL = "https://fgk.chinatax.gov.cn/zcfgk/c102416/c5203902/content.html"
FIFO_SOURCE_URL = "https://www.chinatax.gov.cn/chinatax/n810341/n810765/n812151/n812386/c1082457/content.html"
SHARE_SOURCE_URL = "https://www.csrc.gov.cn/shenzhen/c105614/c1575308/content.shtml"
SUPPORTED_FROM = "2015-09-08"


def anniversary(acquired: date, months: int) -> date:
    year, month = divmod(acquired.year * 12 + acquired.month - 1 + months, 12)
    month += 1
    return date(year, month, min(acquired.day, monthrange(year, month)[1]))


def rate_on(acquired: str, sold: str) -> Decimal:
    bought, sale = date.fromisoformat(acquired), date.fromisoformat(sold)
    if sale < bought or sale.isoformat() < SUPPORTED_FROM:
        raise ValueError("股息税政策或持股期限未覆盖")
    if sale <= anniversary(bought, 1):
        return Decimal("0.20")
    if sale <= anniversary(bought, 12):
        return Decimal("0.10")
    return Decimal("0")


@dataclass
class Lot:
    acquired: str | None
    quantity: int
    cash_dividends_per_share: Decimal = Decimal("0")
    share_taxable_per_share: Decimal = Decimal("0")
    origin: str = "market_buy"
    observed_date: str | None = None


@dataclass
class DividendTax:
    lots: dict[str, list[Lot]] = field(default_factory=dict)
    records: list[dict] = field(default_factory=list)
    gross_entitled: Decimal = Decimal("0")
    share_taxable_entitled: Decimal = Decimal("0")
    unresolved_taxable_base: Decimal = Decimal("0")
    unknown_share_events: list[dict] = field(default_factory=list)
    assessed: Decimal = Decimal("0")
    limitations: set[str] = field(default_factory=set)

    def buy(self, code: str, day: str, quantity: int) -> None:
        self.lots.setdefault(code, []).append(Lot(day, quantity))

    def deliver_shares(self, code: str, quantity: int, acquired: str | None, delivery_day: str) -> None:
        self.lots.setdefault(code, []).append(Lot(acquired, quantity, origin="share_distribution",
                                                   observed_date=delivery_day))
        if acquired is None:
            self.limitations.add("share_acquisition_date_unverified")
        self.lots[code].sort(key=lambda lot: lot.acquired or lot.observed_date)

    def entitlement(self, code: str, quantity: int, amount: Decimal,
                    stock_taxable: Decimal = Decimal("0")) -> None:
        lots = self.lots.get(code, [])
        if sum(lot.quantity for lot in lots) != quantity:
            raise ValueError("股息确权与持股批次不一致")
        for lot in lots:
            lot.cash_dividends_per_share += amount
            lot.share_taxable_per_share += stock_taxable
        self.gross_entitled += amount * quantity
        self.share_taxable_entitled += stock_taxable * quantity

    def sell(self, code: str, day: str, quantity: int) -> Decimal:
        lots = self.lots.get(code, [])
        if quantity > sum(lot.quantity for lot in lots):
            raise ValueError("卖出数量超过税费持股批次")
        remain = quantity
        tax = Decimal("0")
        for lot in lots:
            used = min(remain, lot.quantity)
            if not used:
                break
            gross = lot.cash_dividends_per_share * used
            stock = lot.share_taxable_per_share * used
            basis = gross + stock
            rate = rate_on(lot.acquired, day) if lot.acquired else None
            due = basis * rate if rate is not None else Decimal("0")
            if rate is None and basis:
                self.unresolved_taxable_base += basis
                self.limitations.add("dividend_tax_lot_date_unverified")
            if basis:
                self.records.append({"date": day, "code": code, "acquired": lot.acquired,
                                     "quantity": used, "gross_dividend": str(gross),
                                     "stock_dividend_taxable": str(stock), "taxable_base": str(basis),
                                     "rate": str(rate) if rate is not None else None,
                                     "tax": str(due) if rate is not None else None,
                                     "net_dividend": str(gross - due) if rate is not None else None})
            tax += due
            lot.quantity -= used
            remain -= used
        self.lots[code] = [lot for lot in lots if lot.quantity]
        self.assessed += tax
        return tax

    def potential_tax(self, day: str) -> Decimal:
        return sum((lot.quantity * (lot.cash_dividends_per_share + lot.share_taxable_per_share)
                    * rate_on(lot.acquired, day)
                    for lots in self.lots.values() for lot in lots if lot.acquired), Decimal("0"))

    def unknown_remaining_basis(self) -> Decimal:
        return sum((lot.quantity * (lot.cash_dividends_per_share + lot.share_taxable_per_share)
                    for lots in self.lots.values() for lot in lots if lot.acquired is None), Decimal("0"))
