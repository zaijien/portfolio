"""可复现的交易日历覆盖验证。

目的：让「某月日历是否完整」这件事在两年后仍能被重新核验。

做法（双源交叉，D2）：
  源1 官方休市安排（权威）→ 推导该月应有交易日
  源2 指数日线（独立证据）→ 实际交易日
  两者集合完全相同 → verified_complete；否则 → known_gap 并列出差异

同时记录追溯字段：
  - 公告编号、URL、获取时间
  - 指数数据集的路径、大小、SHA-256
  - 实际验证覆盖的起止日期
  - 验证方法、验证时间

用法：
  python scripts/verify_calendar_coverage.py \
      --month 2025-06 \
      --dataset data/raw/market/0_000001_20250601_20250630_fqt0.parquet \
      --notice-id "上证公告〔2024〕38号" \
      --notice-url "http://big5.sse.com.cn/..." \
      --holiday 2025-06-02 \
      --note "端午节 2025-05-31~06-02 休市，06-03 起开市"
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

OUT_DIR = ROOT / "data" / "coverage"


SOURCE_PREFIX = "1_000001"


def _month_bounds(month: str) -> tuple[date, date]:
    year, mon = (int(x) for x in month.split("-"))
    start = date(year, mon, 1)
    end = date(year + (mon == 12), (mon % 12) + 1, 1) - timedelta(days=1)
    return start, end


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify(
    *,
    month: str | None,
    start_iso: str | None,
    end_iso: str | None,
    dataset: Path,
    holidays: set[str],
    notice_id: str,
    notice_url: str,
    note: str,
    calendar_id: str = "SSE",
    verification_id: str | None = None,
    supersedes: tuple[str, ...] = (),
) -> dict:
    import pandas as pd

    if calendar_id != "SSE":
        raise SystemExit("当前验证脚本仅支持上证指数来源的 SSE 日历")
    # 归一化：单文件入口也必须落到「该目录下的全部指数文件」，
    # 保证比对数据与版本数据来自同一组文件（Codex 复核意见）。
    if dataset.is_file() and not dataset.name.startswith(f"{SOURCE_PREFIX}_"):
        raise SystemExit(
            f"拒绝非上证指数的输入文件: {dataset.name}。"
            f"日历只能由 {SOURCE_PREFIX}（上证指数）验证，个股文件即使日期相同也不行。"
        )
    cache_dir = dataset if dataset.is_dir() else dataset.parent
    sources = sorted(cache_dir.glob(f"{SOURCE_PREFIX}_*_fqt0.parquet"))
    sources = [s for s in sources if s.exists()]
    if not sources:
        raise SystemExit(f"数据集不存在或无指数文件: {dataset}")

    actual: set[str] = set()
    datasets: list[dict] = []
    for path in sources:
        frame = pd.read_parquet(path, columns=["date"])
        actual.update(str(value)[:10] for value in frame["date"].tolist())
        datasets.append({
            "path": path.relative_to(ROOT).as_posix(),
            "sha256": _sha256(path),
            "bytes": path.stat().st_size,
        })

    if start_iso and end_iso:
        start = date.fromisoformat(start_iso)
        end = date.fromisoformat(end_iso)
        month = f"{start_iso}_{end_iso}"
    else:
        start, end = _month_bounds(month)
    expected: set[str] = set()
    day = start
    while day <= end:
        if day.weekday() < 5 and day.isoformat() not in holidays:
            expected.add(day.isoformat())
        day += timedelta(days=1)

    start_iso, end_iso = start.isoformat(), end.isoformat()
    actual_in_month = {d for d in actual if start_iso <= d <= end_iso}
    only_expected = sorted(expected - actual_in_month)
    only_actual = sorted(actual_in_month - expected)
    matched = not only_expected and not only_actual

    # 版本必须由**本次比对所用的同一组日期**计算，而不是另读一次目录
    from combo.calendar import calendar_version_of
    from quant.coverage import dates_sha256

    calendar_version = calendar_version_of(sorted(actual))

    verified_at = datetime.now().astimezone().replace(microsecond=0).isoformat()
    if verification_id is None:
        verification_id = f"{calendar_id}-{month}-v4"
    span_start = start.isoformat()
    span_end = end.isoformat()

    return {
        "manifest_version": 4,
        "verification_id": verification_id,
        "supersedes": list(supersedes),
        "calendar_id": calendar_id,
        "calendar_version": calendar_version,
        "source_kind": "official_notice+index_cross_check",
        "source_secid": "1.000001",
        "scope": (
            f"{calendar_id}；其他交易所同日休市安排可能一致，"
            "但本 manifest 只声明该日历的覆盖"
        ),
        "spans": [{
            "start": span_start,
            "end": span_end,
            "status": "verified_complete" if matched else "known_gap",
            "dates_sha256": dates_sha256(actual_in_month),
            "trading_days": len(actual_in_month),
            "source": f"{notice_id} + {dataset.name}",
            "verified_at": verified_at,
            "method": (
                "双源交叉：官方休市安排推导的工作日交易日 "
                f"({len(expected)}) 与指数日线 ({len(actual_in_month)}) 求集合差"
            ),
            "note": note,
        }],
        "verified_range": {"start": span_start, "end": span_end, "month": month},
        "evidence": {
            "notice_id": notice_id,
            "notice_url": notice_url,
            "notice_retrieved_at": verified_at,
            "dataset_path": datasets[0]["path"] if len(datasets) == 1 else dataset.relative_to(ROOT).as_posix(),
            "dataset_sha256": datasets[0]["sha256"] if len(datasets) == 1 else None,
            "dataset_bytes": datasets[0]["bytes"] if len(datasets) == 1 else None,
            "expected_trading_days": len(expected),
            "actual_trading_days": len(actual_in_month),
            "only_in_notice": only_expected,
            "only_in_dataset": only_actual,
            "symmetric_difference": sorted(set(only_expected) | set(only_actual)),
        },
        "datasets": datasets,
        "sources": [notice_url] + [d["path"] for d in datasets],
        "generated_at": verified_at,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="验证并写出日历覆盖 manifest")
    parser.add_argument("--month", default=None, help="YYYY-MM（与 --start/--end 二选一）")
    parser.add_argument("--start", default=None, help="YYYY-MM-DD")
    parser.add_argument("--end", default=None, help="YYYY-MM-DD")
    parser.add_argument("--dataset", required=True)
    parser.add_argument("--notice-id", required=True)
    parser.add_argument("--notice-url", required=True)
    parser.add_argument("--holiday", action="append", default=[], help="YYYY-MM-DD，可多次")
    parser.add_argument("--note", default="")
    parser.add_argument("--calendar-id", default="SSE")
    parser.add_argument("--output", default=None)
    parser.add_argument("--verification-id", default=None)
    parser.add_argument("--supersede", action="append", default=[])
    args = parser.parse_args()

    dataset_path = Path(args.dataset)
    if not dataset_path.is_absolute():
        dataset_path = (ROOT / dataset_path).resolve()

    manifest = verify(
        month=args.month,
        start_iso=args.start,
        end_iso=args.end,
        dataset=dataset_path,
        holidays=set(args.holiday),
        notice_id=args.notice_id,
        notice_url=args.notice_url,
        note=args.note,
        calendar_id=args.calendar_id,
        verification_id=args.verification_id,
        supersedes=tuple(args.supersede),
    )

    out = Path(args.output) if args.output else (
        OUT_DIR / args.calendar_id.upper() / f"{args.month}-{args.calendar_id.lower()}.coverage.json"
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    ok = not manifest["evidence"]["symmetric_difference"]
    print(f"{'✓ 一致' if ok else '✗ 存在差异'}：{out}")
    print(f"  日历版本: {manifest.get('calendar_version')}")
    print(f"  公告推导 {manifest['evidence']['expected_trading_days']} 天，"
          f"日线 {manifest['evidence']['actual_trading_days']} 天")
    if not ok:
        print("  仅在公告:", manifest["evidence"]["only_in_notice"])
        print("  仅在日线:", manifest["evidence"]["only_in_dataset"])
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
