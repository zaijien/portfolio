from datetime import date

from strategies.corporate_actions import AbsenceReview, Disclosure, freeze_actions


def bundle(dividends, factors, disclosure=None):
    raw = {"688169": {
        "dividends": {"2025": {"error_code": "0", "rows": dividends}},
        "factors": {"error_code": "0", "rows": factors},
    }}
    return freeze_actions(["688169"], "2025-06-01", "2025-06-30", "2026-11-25T10:00:00+08:00",
                          raw, [disclosure] if disclosure else None)


def test_empty_success_keeps_historical_coverage_unknown():
    report = bundle([], [])
    result = report["stocks"]["688169"]
    assert result["status"] == "unknown"
    assert result["coverage_complete"] is False
    assert not result["verified_events"]
    assert report["sha256"] == bundle([], [])["sha256"]


def test_no_event_requires_explicit_review_and_both_queries_successful():
    review = AbsenceReview(code="688169", start=date(2025, 6, 1), end=date(2025, 6, 30),
                           source_url="https://www.sse.com.cn/assortment/stock/list/info/announcement/index.shtml",
                           scope_note="合成用例，验证全区间无事件声明的门禁")
    raw = {"688169": {"dividends": {"2025": {"error_code": "0", "rows": []}},
                      "factors": {"error_code": "0", "rows": []}}}

    def status():
        report = freeze_actions(["688169"], "2025-06-01", "2025-06-30", "2026-11-25T10:00:00+08:00",
                                raw, absence_reviews=[review])
        return report["stocks"]["688169"]["status"]

    assert status() == "verified_none"
    raw["688169"]["factors"]["error_code"] = "1"
    assert status() == "unknown"


def test_official_disclosure_verifies_one_event_and_conflicting_revision_is_retained():
    row = {"code": "sh.688169", "dividOperateDate": "2025-06-24", "dividRegistDate": "2025-06-23",
           "dividPlanDate": "2025-06-17", "dividPayDate": "2025-06-24", "dividStockMarketDate": "2025-06-24",
           "dividCashPsBeforeTax": "1.06964", "dividStocksPs": "0", "dividReserveToStockPs": "0.400000"}
    factor = {"code": "sh.688169", "dividOperateDate": "2025-06-24"}
    disclosure = Disclosure(code="688169", ex_date=date(2025, 6, 24), record_date=date(2025, 6, 23),
                            announced_date=date(2025, 6, 17), pay_date=date(2025, 6, 24),
                            share_effective_date=date(2025, 6, 24), cash_per_share_gross="1.06964",
                            shares_added_per_share="0.4",
                            source_url="https://star.sse.com.cn/disclosure/listedinfo/announcement/c/new/2025-06-17/688169_20250617_7PBL.pdf")
    asset = bundle([row, row], [factor], disclosure)["stocks"]["688169"]
    assert asset["status"] == "events_found"
    assert asset["verified_events"][0]["cash_per_share_gross"] == "1.06964"
    assert asset["verified_events"][0]["historical_available_at"] is None
    assert len(asset["verified_events"]) == 1
    assert asset["coverage_complete"] is False
    revised = {**row, "dividCashPsBeforeTax": "1.07"}
    asset = bundle([row, revised], [factor], disclosure)["stocks"]["688169"]
    assert asset["status"] == "conflict"
    assert len(asset["unverified_events"][0]["provider_candidates"]) == 2
    assert not asset["verified_events"]


def test_reviewed_share_distribution_types_must_match_provider_breakdown():
    row = {"code": "sh.688169", "dividOperateDate": "2025-06-24", "dividRegistDate": "2025-06-23",
           "dividPlanDate": "2025-06-17", "dividPayDate": "2025-06-24", "dividStockMarketDate": "2025-06-24",
           "dividCashPsBeforeTax": "1.06964", "dividStocksPs": "0", "dividReserveToStockPs": "0.400000"}
    proof = {"bonus_shares_per_share": "0", "reserve_shares_per_share": "0.4",
             "taxable_shares_per_share": "0", "basis_available_at": "2025-06-17T18:00:00+08:00",
             "source_url": "https://star.sse.com.cn/example.pdf", "review_note": "隔离测试资本公积证据与原始明细核对"}
    disclosure = Disclosure(code="688169", ex_date=date(2025, 6, 24), record_date=date(2025, 6, 23),
        announced_date=date(2025, 6, 17), pay_date=date(2025, 6, 24), share_effective_date=date(2025, 6, 24),
        cash_per_share_gross="1.06964", shares_added_per_share="0.4",
        source_url="https://star.sse.com.cn/example.pdf", share_tax=proof)
    factor = {"code": "sh.688169", "dividOperateDate": "2025-06-24"}
    assert bundle([row], [factor], disclosure)["stocks"]["688169"]["verified_events"]
    changed = {**row, "dividStocksPs": "0.2", "dividReserveToStockPs": "0.2"}
    assert not bundle([changed], [factor], disclosure)["stocks"]["688169"]["verified_events"]
