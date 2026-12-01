"""Coverage diagnostics shared by the all-A workbench and offline audit."""

from strategies.all_a_evidence import EXCHANGES, LOOKBACK, REBALANCE, BenchmarkRequest, EvidenceSet


def market_coverage(data: EvidenceSet, request: BenchmarkRequest) -> dict:
    cutoff = request.cutoff_time
    assets = {exchange: set() for exchange in EXCHANGES}
    for key, security in data.securities.items():
        assets[security.exchange].add(key)
    markets = {}
    for exchange in EXCHANGES:
        calendar = data.calendars.get(exchange)
        rosters = data.rosters.get(exchange, {})
        sessions = [day for day in calendar.sessions if request.start <= day <= request.end] if calendar else []
        prior = [day for day in calendar.sessions if day < request.start][-LOOKBACK:] if calendar else []
        missing = [day for day in sessions if day not in rosters or not rosters[day].evidence.visible(day, cutoff)]
        review = data.coverage_review.get(exchange)
        keys = assets[exchange]
        markets[exchange] = {
            "calendar_covers_range": bool(calendar and calendar.start <= request.start and calendar.end >= request.end),
            "expected_sessions": len(sessions), "timely_rosters": len(sessions) - len(missing),
            "possible_rebalance_dates": sessions[:-1:REBALANCE],
            "warmup_sessions": len(prior), "warmup_start": prior[0] if prior else None,
            "missing_roster_sessions": missing,
            "review_covers_range": bool(review and review.start <= request.start and review.end >= request.end),
            "securities": len(keys),
            "securities_with_status": len(keys & data.statuses.keys()),
            "securities_with_quotes": len(keys & data.quotes.keys()),
            "securities_with_openings": len(keys & data.openings.keys()),
            "securities_with_action_coverage": len(keys & data.action_coverage.keys()),
            "calendar_source": calendar.evidence.source_url if calendar else None,
            "review_source": review.evidence.source_url if review else None,
        }
    return markets
