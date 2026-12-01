"""Rebuild a saved historical event snapshot without external requests."""

import argparse
import json

from quant.market_snapshot import capture_snapshot
from web.server import DEFAULT_DB, connect, event_detail, run_detail


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("event_id")
    parser.add_argument("run_key")
    args = parser.parse_args()
    with connect(DEFAULT_DB) as conn:
        event = event_detail(conn, args.event_id)
        run = run_detail(conn, args.event_id, args.run_key)
        if not event or not run or run["kind"] != "news" or not run["window"]["information_cutoff_at"]:
            parser.error("该公告没有带信息截止时间的新闻预测")
        snapshot = capture_snapshot(event["event"], args.run_key, run["window"])
    print(json.dumps({key: snapshot[key] for key in ("event_id", "run_key", "kind", "last_eligible_session")},
                     ensure_ascii=False))


if __name__ == "__main__":
    main()
