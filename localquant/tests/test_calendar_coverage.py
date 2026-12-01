"""日历覆盖验证测试（设计 C1–C8）。

只有整窗落在 verified_complete 区间，才允许 valid。
"""

from __future__ import annotations

from pathlib import Path

from quant.coverage import (
    KNOWN_GAP,
    UNVERIFIED,
    VERIFIED,
    CoverageSpan,
    load_manifest,
)
from quant.windows import PARTIAL, UNAVAILABLE, VALID, forward_window
from tests.window_fixtures import coverage_for

CAL = [
    "2025-06-03", "2025-06-04", "2025-06-05", "2025-06-06",
    "2025-06-09", "2025-06-10", "2025-06-11", "2025-06-12", "2025-06-13",
    "2025-06-16", "2025-06-17", "2025-06-18", "2025-06-19", "2025-06-20",
    "2025-06-23", "2025-06-24", "2025-06-25", "2025-06-26", "2025-06-27",
    "2025-06-30",
]
VER = "sse-test"


def _win(event_date: str, *, coverage, horizon: int = 5):
    return forward_window(event_date=event_date, horizon=horizon, calendar=CAL,
                          calendar_version=VER, coverage=coverage)


# ---------------------------------------------------------------------------
# 状态读取
# ---------------------------------------------------------------------------


def test_status_at_and_range() -> None:
    cov = coverage_for(CAL)
    assert cov.status_at("2025-06-11") == VERIFIED
    assert cov.range_status("2025-06-11", "2025-06-17") == VERIFIED
    assert cov.status_at("2025-05-01") is None


def test_overlapping_spans_take_most_conservative() -> None:
    from quant.coverage import CoverageManifest

    cov = CoverageManifest(
        calendar_id="SSE", calendar_version=VER,
        spans=(
            CoverageSpan("2025-06-01", "2025-06-30", VERIFIED),
            CoverageSpan("2025-06-10", "2025-06-12", KNOWN_GAP),
        ),
    )
    assert cov.status_at("2025-06-11") == KNOWN_GAP
    assert cov.status_at("2025-06-13") == VERIFIED


# ---------------------------------------------------------------------------
# 覆盖 → 窗口状态
# ---------------------------------------------------------------------------


def test_verified_range_yields_valid() -> None:
    r = _win("2025-06-10", coverage=coverage_for(CAL))
    assert r.status == VALID
    assert (r.start, r.end) == ("2025-06-11", "2025-06-17")


def test_unverified_range_cannot_yield_valid() -> None:
    r = _win("2025-06-10", coverage=coverage_for(CAL, status=UNVERIFIED))
    assert r.status == UNAVAILABLE
    assert r.reason == "calendar_unverified"


def test_known_gap_cannot_yield_valid() -> None:
    r = _win("2025-06-10", coverage=coverage_for(CAL, status=KNOWN_GAP))
    assert r.status == UNAVAILABLE
    assert r.reason == "calendar_gap"


def test_no_coverage_is_unavailable() -> None:
    r = _win("2025-06-10", coverage=None)
    assert r.status == UNAVAILABLE
    assert r.reason == "calendar_coverage_unknown"


def test_window_extending_beyond_verified_span_is_partial() -> None:
    """起点已验证、整窗未覆盖 → partial，不得假装 valid。"""
    cov = coverage_for(CAL, start="2025-06-03", end="2025-06-13")
    r = _win("2025-06-10", coverage=cov)   # 窗口 06-11 ~ 06-17 越过 06-13
    assert r.status == PARTIAL
    assert r.start == "2025-06-11"
    assert r.end is None
    assert r.reason == "calendar_unverified"


# ---------------------------------------------------------------------------
# 真实 manifest
# ---------------------------------------------------------------------------


def test_real_manifest_for_2025_06() -> None:
    manifest = load_manifest("data/coverage/SSE/2025-06-sse.coverage.json")
    assert manifest is not None
    assert manifest.calendar_id == "SSE"
    assert manifest.range_status("2025-06-03", "2025-06-30") == VERIFIED
    assert manifest.status_at("2025-06-11") == VERIFIED


def test_real_manifest_drives_real_window() -> None:
    manifest = load_manifest("data/coverage/SSE/2025-06-sse.coverage.json")
    from combo.calendar import load_calendar_from_cache

    calendar, version = load_calendar_from_cache(Path("data/raw/market"))
    r = forward_window(event_date="2025-06-11", horizon=5, calendar=calendar,
                       calendar_version=version, coverage=manifest)
    assert r.status == VALID
    assert r.start == "2025-06-12"
    assert r.end == "2025-06-18"


def test_real_manifest_does_not_cover_other_months() -> None:
    manifest = load_manifest("data/coverage/SSE/2025-06-sse.coverage.json")
    assert manifest.status_at("2025-07-16") is None


# ---------------------------------------------------------------------------
# manifest 审计追溯字段
# ---------------------------------------------------------------------------

REQUIRED_EVIDENCE = (
    "notice_id", "notice_url", "notice_retrieved_at",
    "dataset_path", "dataset_sha256", "dataset_bytes",
    "expected_trading_days", "actual_trading_days",
    "only_in_notice", "only_in_dataset", "symmetric_difference",
)


def test_real_manifest_has_audit_fields() -> None:
    import json

    payload = json.loads(
        Path("data/coverage/SSE/2025-06-sse.coverage.json").read_text(encoding="utf-8")
    )
    assert payload["manifest_version"] >= 2
    assert payload["calendar_version"]
    # 实际验证覆盖范围
    assert payload["verified_range"]["month"] == "2025-06"
    assert payload["verified_range"]["start"] <= payload["verified_range"]["end"]
    # span 自身的验证时间
    span = payload["spans"][0]
    assert span["verified_at"]
    assert span["status"] == "verified_complete"
    # 证据字段齐全，其中 dataset_sha256 用于日后判定「当初用的是哪一版数据」
    for key in REQUIRED_EVIDENCE:
        assert key in payload["evidence"], f"缺少审计字段 {key}"
    assert len(payload["evidence"]["dataset_sha256"]) == 64
    assert payload["evidence"]["symmetric_difference"] == []


def test_manifest_dataset_hash_matches_actual_file() -> None:
    """若数据文件被替换，哈希必须暴露出来。"""
    import hashlib
    import json

    payload = json.loads(
        Path("data/coverage/SSE/2025-06-sse.coverage.json").read_text(encoding="utf-8")
    )
    dataset = Path(payload["evidence"]["dataset_path"])
    if not dataset.exists():
        import pytest

        pytest.skip("原始数据集不在本地（data/raw 已被 gitignore）")
    digest = hashlib.sha256(dataset.read_bytes()).hexdigest()
    assert digest == payload["evidence"]["dataset_sha256"]
def test_scoped_calendar_survives_unrelated_dates_but_rejects_in_range_edits():
    from quant.coverage import CoverageManifest, CoverageSpan, VERIFIED, bind_coverage, dates_sha256
    from quant.windows import forward_window

    days = ["2025-06-03", "2025-06-04", "2025-06-05"]
    manifest = CoverageManifest(
        "SSE", "snapshot-original",
        (CoverageSpan("2025-06-03", "2025-06-05", VERIFIED,
                      dates_sha256=dates_sha256(days), trading_days=len(days)),),
        manifest_version=4, source_secid="1.000001",
    )

    def window(snapshot, version, anchor="2025-06-03"):
        bound = bind_coverage(manifest, snapshot, version, calendar_id="SSE", source_secid="1.000001")
        return forward_window(event_date=anchor, horizon=2, calendar=snapshot,
                              calendar_version=version, coverage=bound)

    original = window(days, "snapshot-original")
    assert original.status == "valid"
    assert window(days + ["2026-01-05"], "snapshot-extended") == original
    assert window(days[::2], "snapshot-edited").status == "unavailable"
    assert window(days + ["2026-01-05"], "snapshot-extended", "2025-06-04").status == "partial"
    assert bind_coverage(manifest, days, "snapshot-original",
                         calendar_id="SZSE", source_secid="1.000001") is None
