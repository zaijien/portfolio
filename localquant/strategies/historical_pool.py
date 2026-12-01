"""Freeze dated security rosters and evaluate membership before a decision."""

from datetime import date

from store.timeutil import MARKET_CLOSE, cutoff_on, parse_ts
from strategies.security_history import SHARES, fingerprint, roster_at, versions


def freeze_pool(db, sessions: list[str], codes: list[str]) -> dict:
    """Use the preceding completed session roster, never tomorrow's membership."""
    if sessions != sorted(set(sessions)) or not codes or len(codes) != len(set(codes)):
        raise ValueError("历史股票池日期或候选范围无效")
    records = {day: roster_at(db, day) for day in sessions}
    identities = {}
    for code in codes:
        candidates = versions(db, "security_basic", "sh." + code)
        if len({item["record"]["security_id"] for item in candidates}) == 1:
            identities[code] = candidates[-1]
    body = {"version": 1, "policy": "previous_session_day_end", "scope": sorted(codes),
            "records": records, "identities": identities}
    return {**body, "sha256": fingerprint(body)}


def pool_at(bundle: dict, decision_day: str, previous_day: str, codes: list[str]) -> dict:
    if (bundle.get("version") != 1 or bundle.get("policy") != "previous_session_day_end"
            or bundle.get("scope") != sorted(codes)):
        raise ValueError("历史股票池版本或范围不匹配")
    snapshot = bundle["records"].get(previous_day, {"status": "missing"})
    result = {"date": decision_day, "roster_date": previous_day,
              "source_status": snapshot["status"], "eligible": [], "excluded": {}}
    if snapshot["status"] != "ready":
        return result
    record = snapshot["record"]
    if (fingerprint(record) != snapshot["sha256"] or record["subject"] != previous_day
            or record["kind"] != "daily_roster" or previous_day >= decision_day):
        raise ValueError("历史股票池时点或证据不匹配")
    if parse_ts(record["available_at"]) > cutoff_on(decision_day, MARKET_CLOSE):
        result["source_status"] = "not_yet_available"
        return result
    present = {r["code"][3:] for r in record["rows"] if SHARES.fullmatch(r["code"])}
    result["eligible"] = sorted(present.intersection(codes))
    result["availability_basis"] = record["availability_basis"]
    result["prior_trading_status"] = {row["code"][3:]: row["tradeStatus"] for row in record["rows"]
                                      if row["code"][3:] in result["eligible"] and SHARES.fullmatch(row["code"])}
    result["security_ids"] = {}
    result["listing_dates"] = {}
    for code in result["eligible"]:
        identity = bundle.get("identities", {}).get(code)
        if (not identity or fingerprint(identity["record"]) != identity["sha256"]
                or identity["record"]["subject"] != "sh." + code
                or identity["record"]["list_date"] > previous_day):
            result["source_status"] = "identity_unverified"
        else:
            result["security_ids"][code] = identity["record"]["security_id"]
            result["listing_dates"][code] = identity["record"]["list_date"]
    result["excluded"] = {code: "absent_from_prior_session_roster" for code in sorted(set(codes) - present)}
    result["source_sha256"] = snapshot["sha256"]
    return result


def check_pool(bundle: dict, data, codes: list[str], start: str, *,
               minimum_listing_days: int = 0, exclude_st: bool = False,
               board_filter: str = "all") -> tuple[dict, list[dict]]:
    if bundle.get("sha256") != fingerprint({key: value for key, value in bundle.items() if key != "sha256"}):
        raise ValueError("冻结股票池资料指纹不一致")
    daily, issues = {}, []
    for index, day in enumerate(data.days):
        if day < start or index == 0:
            continue
        daily[day] = pool_at(bundle, day, data.days[index - 1], codes)
        row = daily[day]
        if row["source_status"] != "ready":
            issues.append({"check": "roster_unavailable", **row})
            continue
        previous = data.days[index - 1]
        eligible = []
        for code in row["eligible"]:
            age = (date.fromisoformat(previous) - date.fromisoformat(row["listing_dates"][code])).days
            bar = data.stocks[code].get(previous)
            if board_filter != "all" and ("star" if code.startswith("68") else "main") != board_filter:
                row["excluded"][code] = "board_filter"
            elif age < minimum_listing_days:
                row["excluded"][code] = "listing_age"
            elif exclude_st and (bar is None or bar.risk_warning is None):
                row["excluded"][code] = "historical_risk_warning_unknown"
                issues.append({"check": "historical_risk_warning_unknown", "code": code, "date": previous})
            elif exclude_st and bar.risk_warning:
                row["excluded"][code] = "historical_risk_warning"
            else:
                eligible.append(code)
        row["eligible"] = eligible
    return daily, issues
