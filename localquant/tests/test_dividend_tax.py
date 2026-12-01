from datetime import date
from decimal import Decimal

import pytest

from strategies.action_ledger import Portfolio
from strategies.corporate_actions import Disclosure, ShareTaxEvidence
from strategies.dividend_tax import POLICY, rate_on
from strategies.research_execution import OpeningOrders
from strategies.weekly_research import Bar


@pytest.mark.parametrize(("acquired", "sold", "rate"), [
    ("2025-01-10", "2025-02-10", "0.20"),
    ("2025-01-10", "2025-02-11", "0.10"),
    ("2025-01-10", "2026-01-10", "0.10"),
    ("2025-01-10", "2026-01-11", "0"),
    ("2025-01-31", "2025-02-28", "0.20"),
])
def test_natural_holding_period(acquired, sold, rate):
    assert rate_on(acquired, sold) == Decimal(rate)


def test_fifo_dividend_entitlement_sale_tax_and_late_payment():
    account = Portfolio(50_000, tax_policy=POLICY)
    code = "600001"

    def order(day, side, quantity):
        return OpeningOrders(day).execute(account, code, side, quantity, None,
                                          {day: Bar(10, 10, 10, False)})

    assert order("2025-01-02", "buy", 100)["status"] == "simulated_fill"
    assert order("2025-06-10", "buy", 200)["status"] == "simulated_fill"
    action = Disclosure(code=code, announced_date=date(2025, 6, 11), record_date=date(2025, 6, 13),
                        ex_date=date(2025, 6, 16), pay_date=date(2025, 6, 19),
                        cash_per_share_gross="1", shares_added_per_share="0",
                        source_url="https://www.sse.com.cn/example.pdf")
    account.close_session("2025-06-13", [action])
    account.open_session("2025-06-16")
    before = account.marks({code: 10})
    assert before["cash_receivable"] == 300 and before["dividend_tax_paid"] == 0
    assert before["deployable_value"] == before["value"] - 300
    sale = order("2025-06-16", "sell", 200)
    assert sale["dividend_tax"] == 30
    assert account.tax_paid == 30 and account.dividend_tax.gross_entitled == 300
    assert account.dividend_tax.potential_tax("2025-06-16") == 20
    cash_before = account.cash
    account.close_session("2025-06-18", [action])
    assert account.cash == cash_before
    account.close_session("2025-06-19", [action])
    assert account.cash == cash_before + 300
    assert [row["net_dividend"] for row in account.dividend_tax.records] == ["90.00", "80.00"]


def share_action(*, reviewed: bool):
    proof = ShareTaxEvidence(bonus_shares_per_share="0.2", reserve_shares_per_share="0.3",
        taxable_shares_per_share="0.2", par_value="1", acquired_date=date(2025, 6, 17),
        basis_available_at="2025-06-12T18:00:00+08:00",
        acquisition_available_at="2025-06-17T08:30:00+08:00",
        source_url="https://www.sse.com.cn/example.pdf", review_note="隔离测试的送红股和新取得股份资料")
    return Disclosure(code="600001", announced_date=date(2025, 6, 11), record_date=date(2025, 6, 13),
        ex_date=date(2025, 6, 16), pay_date=date(2025, 6, 19), share_effective_date=date(2025, 6, 17),
        cash_per_share_gross="0.1", shares_added_per_share="0.5",
        source_url="https://www.sse.com.cn/example.pdf", share_tax=proof if reviewed else None)


@pytest.mark.parametrize("reviewed", [True, False])
def test_share_distribution_tax_basis_and_acquisition_are_separate(reviewed):
    account = Portfolio(50_000, tax_policy=POLICY)
    code = "600001"
    account.positions[code] = 100
    account.register_buy(code, "2025-01-02", 100)
    action = share_action(reviewed=reviewed)
    account.close_session("2025-06-13", [action])
    account.open_session("2025-06-16")
    assert account.pending_shares(code) == 50
    account.open_session("2025-06-17")
    lots = account.dividend_tax.lots[code]
    assert lots[0].acquired == "2025-01-02" and lots[0].quantity == 100
    assert lots[1].quantity == 50 and lots[1].origin == "share_distribution"
    assert lots[1].acquired == ("2025-06-17" if reviewed else None)
    assert account.dividend_tax.share_taxable_entitled == (20 if reviewed else 0)
    if reviewed:
        assert not account.dividend_tax.limitations
    else:
        assert account.dividend_tax.limitations == {
            "share_distribution_tax_basis_unverified", "share_acquisition_date_unverified"}
        assert account.dividend_tax.unknown_share_events[0]["shares"] == 50
    sale = OpeningOrders("2025-06-20").execute(account, code, "sell", 100, None,
                                               {"2025-06-20": Bar(10, 10, 10, False)})
    assert sale["dividend_tax"] == (3 if reviewed else 1)
    assert account.positions[code] == 50
    if not reviewed:
        account.dividend_tax.entitlement(code, 50, Decimal("1"))
        assert account.dividend_tax.unknown_remaining_basis() == 50
        assert account.dividend_tax.sell(code, "2025-06-23", 50) == 0
        assert account.dividend_tax.unresolved_taxable_base == 50
        assert account.dividend_tax.records[-1]["tax"] is None


def test_late_share_tax_proof_is_rejected():
    action = share_action(reviewed=True).model_dump()
    action["share_tax"]["basis_available_at"] = "2025-06-13T15:00:01+08:00"
    with pytest.raises(ValueError, match="送转税基"):
        Disclosure.model_validate(action)


def test_reviewed_tax_basis_does_not_require_inventing_acquisition_date():
    action = share_action(reviewed=True).model_dump()
    action["share_tax"]["acquired_date"] = None
    action["share_tax"]["acquisition_available_at"] = None
    account = Portfolio(1000, {"600001": 100}, tax_policy=POLICY)
    account.register_buy("600001", "2025-01-02", 100)
    account.close_session("2025-06-13", [Disclosure.model_validate(action)])
    assert account.dividend_tax.share_taxable_entitled == 20
    account.open_session("2025-06-17")
    assert account.dividend_tax.lots["600001"][-1].acquired is None
    assert account.dividend_tax.limitations == {"share_acquisition_date_unverified"}


def test_unsupported_tax_date_and_mismatched_lots_block_before_mutation():
    account = Portfolio(1000, {"600001": 100}, tax_policy=POLICY)
    before = account.cash
    assert OpeningOrders("2015-09-07").execute(account, "600001", "sell", 100, None, {})["reason"] == "tax_rules_uncovered"
    day = "2025-06-20"
    assert OpeningOrders(day).execute(account, "600001", "sell", 100, None,
                                      {day: Bar(10, 10, 10, False)})["reason"] == "tax_lot_mismatch"
    assert account.cash == before and account.positions == {"600001": 100}
