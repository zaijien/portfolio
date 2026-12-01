"""Collect or import date-scoped BaoStock evidence without replacing older versions."""

import argparse
from contextlib import closing
from datetime import date
import json
from pathlib import Path

from data_layer.sources.baostock_history import history_session
from data_layer.sources.baostock_daily import daily_session
from store.db import apply_migrations, connect
from store.timeutil import iso_ts, now
from strategies.security_history import (
    capture_roster, identity_record, quote_record, reviewed_roster_record, roster_record, save_evidence, security_state_at,
)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=Path("data/processed/security_history/history.db"))
    parser.add_argument("--days", nargs="*", default=[])
    parser.add_argument("--codes", nargs="*", default=[])
    parser.add_argument("--import-probe", type=Path)
    parser.add_argument("--quotes-from-listing", action="store_true", help="随证券基本资料补采上市至摘牌或当前日的原始行情")
    parser.add_argument("--lifecycle", type=Path, help="导入人工核验的交易所退市事件 JSON 列表")
    parser.add_argument("--reviewed-roster", type=Path, help="导入逐日核验的交易所历史名单及公布时间")
    parser.add_argument("--inspect", nargs=2, metavar=("CODE", "SESSION"),
                        help="查询已保存的历史证券状态，例如 600555 2022-07-06")
    parser.add_argument("--as-of", help="查询时点，默认所选交易日日末")
    args = parser.parse_args(argv)
    if args.inspect:
        with closing(connect(args.database, readonly=True)) as db:
            print(json.dumps(security_state_at(db, *args.inspect, as_of=args.as_of), ensure_ascii=False, indent=2))
        return
    if not (args.days or args.codes or args.import_probe or args.lifecycle or args.reviewed_roster):
        parser.error("请指定证券名单日期、证券代码或已有的原始抽查文件")
    with closing(connect(args.database)) as db:
        apply_migrations(db)
        if args.reviewed_roster:
            for item in json.loads(args.reviewed_roster.read_bytes()):
                record = reviewed_roster_record(item["session"], item["rows"], iso_ts(now()),
                                                published_at=item["published_at"], source_url=item["source_url"],
                                                review_note=item["review_note"])
                print(item["session"], save_evidence(db, record))
        if args.lifecycle:
            from strategies.retirement import parse_events
            rows = json.loads(args.lifecycle.read_bytes())
            for event in parse_events(rows, sorted({row["code"] for row in rows})):
                record = {"provider": "reviewed_exchange_evidence", "kind": "lifecycle",
                          "subject": "sh." + event.code, "captured_at": iso_ts(now()),
                          "event": event.model_dump(mode="json")}
                print(event.code, event.kind, save_evidence(db, record))
        if args.import_probe:
            raw = json.loads(args.import_probe.read_bytes())
            captured = iso_ts(now())
            for session, rows in raw["snapshots"].items():
                record = roster_record(session, rows, captured)
                record["capture_basis"] = "import_time_original_request_time_unknown"
                print(session, save_evidence(db, record))
            for row in raw["security"]:
                record = identity_record(row["code"], [row], captured)
                record["capture_basis"] = "import_time_original_request_time_unknown"
                print(row["code"], save_evidence(db, record))
            if raw.get("delisted_quotes"):
                rows = raw["delisted_quotes"]
                record = quote_record(rows[0]["code"], rows, rows[0]["date"], rows[-1]["date"], captured)
                record["capture_basis"] = "import_time_original_request_time_unknown"
                print("quotes", save_evidence(db, record))
        identities = []
        if args.days or args.codes:
            with history_session() as (roster, identity):
                for session in args.days:
                    print(session, capture_roster(db, session, roster), flush=True)
                for code in args.codes:
                    rows = identity(code)
                    record = identity_record(code, rows, iso_ts(now()))
                    identities.append(record)
                    print(code, save_evidence(db, record), flush=True)
        if args.quotes_from_listing and identities:
            with daily_session() as fetch:
                for identity in identities:
                    code = identity["subject"]
                    start, end = identity["list_date"], identity["delist_date"] or now().date().isoformat()
                    rows = fetch(code[3:], date.fromisoformat(start), date.fromisoformat(end))
                    print(code, "quotes", save_evidence(db, quote_record(
                        code, rows, start, end, iso_ts(now()))), flush=True)


if __name__ == "__main__":
    main()
