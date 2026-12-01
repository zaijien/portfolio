"""测试用的覆盖区间构造器。

生产环境的 manifest 来自 `data/coverage/SSE/*.coverage.json`；
测试里按需构造，避免依赖真实数据文件。
"""

from __future__ import annotations

from quant.coverage import VERIFIED, CoverageManifest, CoverageSpan


def coverage_for(
    days: list[str], *, status: str = VERIFIED, calendar_version: str = "sse-test",
    start: str | None = None, end: str | None = None,
) -> CoverageManifest:
    if not days:
        raise ValueError("days 不能为空")
    return CoverageManifest(
        calendar_id="SSE",
        calendar_version=calendar_version,
        spans=(CoverageSpan(
            start=start or days[0],
            end=end or days[-1],
            status=status,
            source="test",
            verified_at="2026-01-01T00:00:00+08:00",
            method="test fixture",
        ),),
    )
