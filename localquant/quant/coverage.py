"""交易日历覆盖验证（W10）。

问题：日历只是一个日期列表，无法区分「那天休市」与「那天数据缺失」。
后者会让后续所有「第 N 个交易日」前移一位——窗口算得再准，也是算在错的数据上。

因此引入**覆盖区间**：只有经过独立来源核对的区间，才允许产出 `valid` 窗口。

三态（重叠时取最保守）：
  verified_complete > unverified > known_gap

manifest 放在数据目录（`data/coverage/<calendar_id>/`），纳入版本管理；
验证依据与其变更历史都保留，不覆盖旧记录（新验证写新文件）。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path
from typing import Any, Iterable

VERIFIED = "verified_complete"
UNVERIFIED = "unverified"
KNOWN_GAP = "known_gap"

#: 越靠前越保守
_SEVERITY = {VERIFIED: 0, UNVERIFIED: 1, KNOWN_GAP: 2}

DEFAULT_MANIFEST_DIR = Path(__file__).resolve().parent.parent / "data" / "coverage"


@dataclass(frozen=True)
class CoverageSpan:
    start: str
    end: str
    status: str
    source: str | None = None
    verified_at: str | None = None
    method: str | None = None
    note: str | None = None
    dates_sha256: str | None = None
    trading_days: int | None = None


@dataclass(frozen=True)
class CoverageManifest:
    calendar_id: str
    calendar_version: str | None
    spans: tuple[CoverageSpan, ...]
    generated_at: str | None = None
    sources: tuple[str, ...] = ()
    manifest_version: int = 1
    source_secid: str | None = None

    def verified_version(self, start: str, end: str, fallback: str) -> str | None:
        if self.range_status(start, end) != VERIFIED:
            return None
        if self.manifest_version < 4:
            return fallback
        matching = sorted(
            f"{self.calendar_id.lower()}-span:{span.start}:{span.end}:{span.dates_sha256}"
            for span in self.spans
            if span.status == VERIFIED and span.dates_sha256 and span.start <= start <= end <= span.end
        )
        return matching[0] if matching else None

    def status_at(self, day: str) -> str | None:
        """该日期的覆盖状态；无任何区间覆盖时返回 None。"""
        target = _parse(day)
        if target is None:
            return None
        worst: str | None = None
        for span in self.spans:
            lo, hi = _parse(span.start), _parse(span.end)
            if lo is None or hi is None:
                continue
            if lo <= target <= hi:
                if worst is None or _SEVERITY[span.status] > _SEVERITY[worst]:
                    worst = span.status
        return worst

    def range_status(self, start: str, end: str) -> str | None:
        """整个区间的覆盖状态（取区间内最保守的状态）。

        任何一个日期没有覆盖 → None（视为未知）。
        """
        lo, hi = _parse(start), _parse(end)
        if lo is None or hi is None:
            return None
        covered_days = [
            span for span in self.spans
            if _parse(span.start) and _parse(span.end)
            and _parse(span.start) <= hi and _parse(span.end) >= lo
        ]
        if not covered_days:
            return None
        # 用保守状态：只要与 known_gap 相交就是 gap；否则有 unverified 就是 unverified
        if any(span.status == KNOWN_GAP for span in covered_days):
            return KNOWN_GAP
        if any(span.status == UNVERIFIED for span in covered_days):
            return UNVERIFIED
        # 全部是 verified：要求 verified 区间能完整覆盖 [lo, hi]
        for span in covered_days:
            if span.status == VERIFIED and _parse(span.start) <= lo and _parse(span.end) >= hi:
                return VERIFIED
        return UNVERIFIED


def _parse(value: str | None) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except (ValueError, TypeError):
        return None


def _span_from(payload: dict[str, Any]) -> CoverageSpan:
    return CoverageSpan(
        start=str(payload["start"]),
        end=str(payload["end"]),
        status=str(payload["status"]),
        source=payload.get("source"),
        verified_at=payload.get("verified_at"),
        method=payload.get("method"),
        note=payload.get("note"),
        dates_sha256=payload.get("dates_sha256"),
        trading_days=payload.get("trading_days"),
    )


def load_manifest(path: str | Path) -> CoverageManifest | None:
    path = Path(path)
    if not path.exists():
        return None
    payload = json.loads(path.read_text(encoding="utf-8"))
    return CoverageManifest(
        calendar_id=str(payload.get("calendar_id", "SSE")),
        calendar_version=payload.get("calendar_version"),
        spans=tuple(_span_from(item) for item in payload.get("spans", [])),
        generated_at=payload.get("generated_at"),
        sources=tuple(payload.get("sources", [])),
        manifest_version=payload.get("manifest_version", 1),
        source_secid=payload.get("source_secid"),
    )


def find_manifest(
    calendar_id: str = "SSE", *, directory: str | Path | None = None
) -> CoverageManifest | None:
    """按日历 ID 找最新一份 manifest（文件名排序，取最后一个）。"""
    base = Path(directory) if directory else DEFAULT_MANIFEST_DIR
    folder = base / calendar_id.upper()
    if not folder.exists():
        return None
    files = sorted(folder.glob("*.coverage.json"))
    if not files:
        return None
    return load_manifest(files[-1])


def covers_verified(manifest: CoverageManifest | None, start: str, end: str) -> bool:
    if manifest is None:
        return False
    return manifest.range_status(start, end) == VERIFIED


def dates_sha256(days: Iterable[str]) -> str:
    return hashlib.sha256("\n".join(sorted(set(days))).encode("utf-8")).hexdigest()


def bind_coverage(
    manifest: CoverageManifest | None, days: Iterable[str], version: str,
    *, calendar_id: str, source_secid: str,
) -> CoverageManifest | None:
    """Check evidence against the supplied calendar snapshot before using it."""
    if manifest is None or manifest.calendar_id != calendar_id:
        return None
    if manifest.manifest_version < 4:
        return manifest if manifest.calendar_version == version else None
    if manifest.source_secid != source_secid:
        return None
    ordered = sorted(set(days))
    spans = []
    for span in manifest.spans:
        if span.status == VERIFIED:
            scoped = [day for day in ordered if span.start <= day <= span.end]
            if span.trading_days != len(scoped) or not scoped or span.dates_sha256 != dates_sha256(scoped):
                span = replace(span, status=KNOWN_GAP)
        spans.append(span)
    return replace(manifest, spans=tuple(spans))


def verified_days(manifest: CoverageManifest | None) -> Iterable[str]:
    if manifest is None:
        return ()
    return (span.start for span in manifest.spans if span.status == VERIFIED)
