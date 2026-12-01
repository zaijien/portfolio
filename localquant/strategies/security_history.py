"""Append-only historical roster, security identity and lifecycle evidence."""

from datetime import date
from hashlib import sha256
import json
import re
from urllib.parse import urlsplit

from store.timeutil import PUBLICATION_DAY_END, cutoff_on, iso_ts, now, parse_ts


SHARES = re.compile(r"sh\.(?:60|68)[0-9]{4}")


def fingerprint(content: dict) -> str:
    return sha256(json.dumps(content, sort_keys=True, ensure_ascii=False,
                             separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()


def day(value: str) -> str:
    if date.fromisoformat(value).isoformat() != value:
        raise ValueError("日期须为 YYYY-MM-DD")
    return value


def roster_record(session: str, rows: list[dict], captured_at: str) -> dict:
    day(session)
    captured = parse_ts(captured_at)
    available = cutoff_on(session, PUBLICATION_DAY_END)
    if captured < available or not rows:
        raise ValueError("日终证券名单尚未完成或来源返回空记录")
    symbols = [row["code"] for row in rows]
    if len(symbols) != len(set(symbols)) or any(
        not re.fullmatch(r"(sh|sz|bj)\.[0-9]{6}", code) for code in symbols
    ):
        raise ValueError("证券名单存在重复或无效的市场代码")
    if not any(SHARES.fullmatch(code) for code in symbols):
        raise ValueError("证券名单未包含沪市研究范围，无法确认覆盖")
    if any(row.get("tradeStatus") not in ("0", "1", "") for row in rows):
        raise ValueError("证券名单交易状态未知")
    return {"provider": "baostock", "kind": "daily_roster", "subject": session,
            "captured_at": iso_ts(captured), "available_at": iso_ts(available),
            "availability_basis": "historical_session_day_end_assumption",
            "rows": rows}


def reviewed_roster_record(session: str, rows: list[dict], captured_at: str, *,
                           published_at: str, source_url: str, review_note: str) -> dict:
    record = roster_record(session, rows, captured_at)
    source = urlsplit(source_url)
    published = parse_ts(published_at)
    if (source.scheme != "https" or source.hostname not in ("www.sse.com.cn", "sse.com.cn")
            or not review_note.strip() or published > parse_ts(captured_at)):
        raise ValueError("历史名单需要上交所来源、历史发布时间和独立核验说明")
    record.update(provider="reviewed_exchange_evidence", published_at=iso_ts(published),
                  available_at=iso_ts(max(published, parse_ts(record["available_at"]))),
                  source_url=source_url, review_note=review_note,
                  availability_basis="reviewed_historical_publication")
    return record


def identity_record(symbol: str, rows: list[dict], captured_at: str) -> dict:
    if not SHARES.fullmatch(symbol) or len(rows) != 1 or rows[0].get("code") != symbol:
        raise ValueError("证券身份查询不唯一或市场代码不符")
    row = rows[0]
    listed = day(row["ipoDate"])
    delisted = day(row["outDate"]) if row.get("outDate") else None
    if row.get("type") != "1" or (delisted and delisted < listed):
        raise ValueError("证券类别或上市区间无效")
    return {"provider": "baostock", "kind": "security_basic", "subject": symbol,
            "captured_at": iso_ts(parse_ts(captured_at)), "security_id": f"{symbol}@{listed}",
            "list_date": listed, "delist_date": delisted, "rows": rows}


def quote_record(symbol: str, rows: list[dict], start: str, end: str, captured_at: str) -> dict:
    if not SHARES.fullmatch(symbol) or day(start) > day(end):
        raise ValueError("证券行情抓取范围无效")
    days = [day(row["date"]) for row in rows]
    if len(set(days)) != len(days) or any(
        row["code"] != symbol or not start <= row["date"] <= end for row in rows
    ):
        raise ValueError("行情返回证券、日期或重复记录不符")
    return {"provider": "baostock", "kind": "daily_quotes", "subject": symbol,
            "start": start, "end": end, "adjustflag": "3", "captured_at": iso_ts(parse_ts(captured_at)),
            "coverage": "returned_rows_only" if rows else "unknown", "rows": rows}


def save_evidence(db, record: dict) -> str:
    digest = fingerprint(record)
    with db:
        db.execute("""INSERT OR IGNORE INTO security_history_evidence
            (sha256,provider,kind,subject,captured_at,payload) VALUES (?,?,?,?,?,?)""",
                   (digest, record["provider"], record["kind"], record["subject"],
                    record["captured_at"], json.dumps(record, ensure_ascii=False, sort_keys=True)))
    return digest


def versions(db, kind: str, subject: str) -> list[dict]:
    results = []
    for row in db.execute("""SELECT sha256,payload FROM security_history_evidence
        WHERE kind=? AND subject=? ORDER BY captured_at,sha256""", (kind, subject)):
        payload = json.loads(row["payload"])
        if fingerprint(payload) != row["sha256"]:
            raise ValueError("历史证券资料指纹不一致")
        results.append({"sha256": row["sha256"], "record": payload})
    return results


def roster_at(db, session: str, *, captured_through: str | None = None) -> dict:
    records = versions(db, "daily_roster", day(session))
    if captured_through:
        cutoff = parse_ts(captured_through)
        records = [row for row in records if parse_ts(row["record"]["captured_at"]) <= cutoff]
    if not records:
        return {"status": "missing", "session": session}
    # A later provider response can correct membership. Preserve disagreement for review.
    memberships = [{(r["code"], r["tradeStatus"]) for r in item["record"]["rows"] if SHARES.fullmatch(r["code"])}
                   for item in records]
    if any(rows != memberships[0] for rows in memberships[1:]):
        return {"status": "conflict", "session": session, "versions": [row["sha256"] for row in records]}
    reviewed = [row for row in records if row["record"].get("availability_basis") == "reviewed_historical_publication"]
    return {"status": "ready", **(reviewed[-1] if reviewed else records[-1])}


def capture_roster(db, session: str, fetch) -> str:
    return save_evidence(db, roster_record(session, fetch(session), iso_ts(now())))


def lifecycle_for(db, codes: list[str]) -> list[dict]:
    from strategies.retirement import parse_events
    unique = {}
    for code in codes:
        for version in versions(db, "lifecycle", "sh." + code):
            event = version["record"]["event"]
            unique[fingerprint(event)] = event
    return [event.model_dump(mode="json") for event in parse_events(list(unique.values()), codes)]


def security_state_at(db, code: str, session: str, as_of: str | None = None) -> dict:
    """Inspect one historical session without carrying the current name/status backward."""
    day(session)
    if not re.fullmatch(r"(60|68)[0-9]{4}", code):
        raise ValueError("请输入有效沪市股票代码")
    cutoff = parse_ts(as_of) if as_of else cutoff_on(session, PUBLICATION_DAY_END)
    result = {"code": code, "session": session, "as_of": iso_ts(cutoff),
              "membership": "unknown", "trading_status": "unknown", "risk_warning": None}
    roster = roster_at(db, session)
    if roster["status"] == "ready":
        record = roster["record"]
        if parse_ts(record["available_at"]) <= cutoff:
            row = next((item for item in record["rows"] if item["code"] == "sh." + code), None)
            result.update(membership="present" if row else "absent", roster_sha256=roster["sha256"],
                          availability_basis=record["availability_basis"])
            if row:
                result["trading_status"] = {"1": "traded", "0": "not_traded"}.get(row["tradeStatus"], "unknown")
    if cutoff >= cutoff_on(session, PUBLICATION_DAY_END):
        evidence = []
        for item in versions(db, "daily_quotes", "sh." + code):
            for row in item["record"]["rows"]:
                if row["date"] == session and row.get("isST") in ("0", "1"):
                    evidence.append((row["isST"], item["sha256"]))
        if evidence and len({value for value, _ in evidence}) == 1:
            result["risk_warning"] = evidence[0][0] == "1"
            result["risk_warning_evidence"] = [digest for _, digest in evidence]
        elif evidence:
            result["risk_warning_conflict"] = True
    result["lifecycle"] = [event for event in lifecycle_for(db, [code])
                           if event["effective_date"] <= min(session, cutoff.date().isoformat())
                           and parse_ts(event["available_at"]) <= cutoff]
    return result
