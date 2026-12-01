"""Freeze a read-only BaoStock query and optional reviewed SSE disclosure facts."""

import argparse
from importlib.metadata import version
import json
from pathlib import Path

from pydantic import TypeAdapter

from agents.strategy_research import save_report
from data_layer.sources.baostock_actions import collect_actions
from store.timeutil import iso_ts, now
from strategies.corporate_actions import AbsenceReview, Disclosure, freeze_actions, validate_scope


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="冻结公司行为来源和覆盖状态")
    parser.add_argument("--stocks", nargs="+", required=True)
    parser.add_argument("--start", required=True)
    parser.add_argument("--end", required=True)
    parser.add_argument("--disclosures", type=Path, help="经人工逐项核对的上交所公告事实 JSON")
    parser.add_argument("--coverage-reviews", "--absence-reviews", dest="coverage_reviews", type=Path,
                        help="逐项独立核对指定区间全部相关披露后形成的复核 JSON")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.output.exists():
            raise ValueError("输出已存在，请使用新文件名")
        validate_scope(args.stocks, args.start, args.end)
        disclosures = (TypeAdapter(list[Disclosure]).validate_json(args.disclosures.read_bytes())
                       if args.disclosures else None)
        absence = (TypeAdapter(list[AbsenceReview]).validate_json(args.coverage_reviews.read_bytes())
                   if args.coverage_reviews else None)
        raw = collect_actions(args.stocks, args.start, args.end)
        result = freeze_actions(args.stocks, args.start, args.end, iso_ts(now()), raw, disclosures, absence,
                                provider_version=version("baostock"))
        save_report(args.output, result)
    except (ValueError, OSError, RuntimeError, ImportError) as exc:
        parser.exit(1, f"公司行为采集失败：{exc}\n")
    print(json.dumps({code: data["status"] for code, data in result["stocks"].items()}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
