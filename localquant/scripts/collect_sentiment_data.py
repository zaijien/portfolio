"""Archive two official index rosters and build a measured market preview."""

import argparse
from datetime import date, timedelta
from math import isfinite
from pathlib import Path

from agents.sentiment_agent import CUTOFF_HOUR, MARKET_CLOSED_HOUR, DailyInput, compute_groups
from agents.strategy_research import save_report
from data_layer.http import PoliteClient
from data_layer.sources.baostock_daily import daily_session
from data_layer.sources.csindex_members import fetch_members
from quant.sse_schedule import scheduled_after, scheduled_session
from scripts.sentiment_study import STORE
from store.timeutil import iso_ts, now
from strategies.sentiment_calendar import check_observed

INDEXES = (
    ("000006", "上证地产指数（沪市 A 股成分）", "industry"),
    ("930713", "中证人工智能主题（沪市子集）", "theme"),
)


def daily_input(bars, groups, day: str, received: str, *, session: bool) -> DailyInput:
    quotes = {}
    for code in {code for group in groups for code in group["codes"]}:
        row = bars[code].get(day)
        if not row:
            continue
        if row["tradestatus"] == "0":
            quotes[code] = {"suspended": True}
        elif row["tradestatus"] == "1" and row["pctChg"] != "" and row["amount"] != "":
            quotes[code] = {"change": float(row["pctChg"]) / 100, "amount_cny": float(row["amount"]),
                            "open_price": float(row["open"]), "close_price": float(row["close"])}
            if row.get("preclose"):
                reference = float(row["preclose"])
                if isfinite(reference) and reference > 0:
                    quotes[code]["reference_close"] = reference
            if row.get("isST") in ("0", "1"):
                quotes[code]["risk_warning"] = row["isST"] == "1"
    index = bars["000001"][day]
    return DailyInput.model_validate({
        "trade_date": day, "market": "SSE", "quote_source": "BaoStock daily",
        "quote_observed_at": received, "benchmark": "sh.000001",
        "benchmark_change": float(index["pctChg"]) / 100, "benchmark_close": float(index["close"]),
        "groups": groups, "quotes": quotes,
        "membership_basis": "point_in_time" if session else "current_roster_preview",
    })


def collect(root: Path, *, session: bool = False) -> Path:
    tracked_at = now()
    if session and (not scheduled_session(tracked_at.date())
                    or not MARKET_CLOSED_HOUR <= tracked_at.hour < CUTOFF_HOUR):
        raise ValueError("当日采集必须在已经公布的交易日 15:00 至 18:00 间运行")
    archive = root / "source" / tracked_at.strftime("%Y%m%dT%H%M%S%f")
    archive.mkdir(parents=True)
    memberships = {}
    groups = []
    with PoliteClient() as client:
        for code, label, kind in INDEXES:
            latest, workbook = fetch_members(client, code)
            earlier, weights = fetch_members(client, code, weights=True)
            (archive / f"{code}cons.xls").write_bytes(workbook)
            (archive / f"{code}closeweight.xls").write_bytes(weights)
            memberships[code] = {
                "latest": latest, "reference_weights": earlier,
                "sse_a_rosters_match": latest["sse_a_codes"] == earlier["sse_a_codes"],
            }
            groups.append({"id": code, "label": label, "kind": kind, "codes": latest["sse_a_codes"],
                           "membership_source": latest["url"], "membership_known_at": latest["retrieved_at"],
                           "effective_from": latest["snapshot_date"]})
    snapshots = {date.fromisoformat(group["effective_from"]) for group in groups}
    if len(snapshots) != 1:
        raise ValueError("两个指数的官网文件日期不一致")
    roster_day = snapshots.pop()
    end = tracked_at.date() if session else roster_day
    if session and roster_day != end and scheduled_after(roster_day) != end:
        raise ValueError("官网成分早于上一计划交易日或尚未生效")
    codes = sorted({code for group in groups for code in group["codes"]})
    start = end - timedelta(days=7 if session else 40)
    bars = {}
    with daily_session() as fetch:
        for code in ("000001", *codes):
            entries = fetch(code, start, end)
            if len({row["date"] for row in entries}) != len(entries) or any(
                row["code"] != f"sh.{code}" or not start <= date.fromisoformat(row["date"]) <= end
                for row in entries
            ):
                raise ValueError(f"{code} 行情代码或交易日期不一致")
            bars[code] = {row["date"]: row for row in entries}
    received_at = now()
    received = iso_ts(received_at)
    save_report(archive / "baostock-daily.json", {"received_at": received, "rows": bars})
    if end.isoformat() not in bars["000001"]:
        raise ValueError("日线源尚未提供成分文件当日的上证指数")
    calendar = check_observed(root, bars["000001"], through=end, source_record=str(archive / "baostock-daily.json"))
    if session and (received_at.date() != end or (received_at.hour, received_at.minute, received_at.second)
                    > (CUTOFF_HOUR, 0, 0)):
        raise ValueError("行情在截止后实收，原始文件已归档")
    dates = sorted(bars["000001"])[-1 if session else -21:]
    inputs = [daily_input(bars, groups, day, received, session=session) for day in dates]
    today = inputs[-1]
    data = [day.model_dump(mode="json") for day in inputs]
    save_report(archive / "inputs.json", {"memberships": memberships, "sessions": data,
                                        "observed_calendar": str(calendar) if calendar else None})
    if session:
        quality = compute_groups(today, [])
        incomplete = [f'{info["label"]} {info["coverage"]:.1%}' for info in quality.values() if not info["usable"]]
        if incomplete:
            raise ValueError(f"截面覆盖未达门槛：{'、'.join(incomplete)}")
        output = root / "daily" / f"{today.trade_date}.json"
        save_report(output, today.model_dump(mode="json"))
        return output
    result = {
        "schema_version": 1, "mode": "preview", "data_kind": "real_current_roster",
        "trade_date": today.trade_date.isoformat(), "captured_at": received,
        "quote_source": today.quote_source, "benchmark": today.benchmark,
        "source_archive": str(archive), "memberships": memberships,
        "groups": compute_groups(today, inputs[:-1]),
    }
    output = root / "preview" / f"{today.trade_date}-real-{tracked_at.strftime('%H%M%S')}.json"
    save_report(output, result)
    return output


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=STORE)
    parser.add_argument("--session", action="store_true", help="在当日盘后收集带实际时间的截面")
    args = parser.parse_args(argv)
    try:
        output = collect(args.root, session=args.session)
    except (OSError, RuntimeError, ValueError, ImportError) as exc:
        parser.exit(1, f"板块情绪采集失败：{exc}\n")
    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
