"""预测窗口的统一计算入口。

**全系统只有这一处实现「事件日 → 未来 N 个交易日」的推导。**
combo（多 Agent 协作）与 H3（回测）都必须调用这里，不允许各自写偏移逻辑——
历史上两套实现曾各自错在相反的案例上（见 reports/WINDOW-AUDIT-001.md C1/C2）。

四条硬规则（D1–D4）：
  1. 事件日期原样使用，不因周末/节假日/日历边界而改写；
  2. 窗口**严格晚于**事件日：起点是事件日之后的第一个交易日，事件当日不计入；
  3. 终点可以超出日历末端（预测阶段不需要未来行情），此时状态为 partial；
  4. 无法证明数据可靠时 fail closed：锚点越界 → unavailable，禁止静默平移。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Sequence

VALID = "valid"
PARTIAL = "partial"
UNAVAILABLE = "unavailable"
UNKNOWN = "unknown"

STATUSES = frozenset({VALID, PARTIAL, UNAVAILABLE, UNKNOWN})

#: 只有这个状态允许进入正式评估
FORMALLY_EVALUABLE = frozenset({VALID})


@dataclass(frozen=True)
class ForwardWindow:
    status: str
    start: str | None = None
    end: str | None = None
    length: int | None = None
    calendar_version: str | None = None
    reason: str | None = None
    available_days: int = 0

    @property
    def is_valid(self) -> bool:
        return self.status == VALID


def is_formally_evaluable(status: str | None) -> bool:
    """能否进入正式评估。None / unknown / partial / unavailable 一律不行。"""
    return status in FORMALLY_EVALUABLE


def _parse_day(value: str) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except (ValueError, TypeError):
        return None


def first_trading_day_after(event_date: str, calendar: Sequence[str]) -> str | None:
    """事件日之后（**严格晚于**）的第一个交易日。

    周末/节假日锚点会自然落到下一个交易日；锚点之后没有交易日则返回 None。
    不做任何平移或猜测。
    """
    anchor = _parse_day(event_date)
    if anchor is None:
        return None
    for day in calendar:
        try:
            candidate = date.fromisoformat(day)
        except ValueError:
            continue
        if candidate > anchor:
            return day
    return None


def forward_window(
    *,
    event_date: str,
    horizon: int,
    calendar: Sequence[str],
    calendar_version: str | None,
    coverage: "CoverageManifest | None" = None,
) -> ForwardWindow:
    """事件日之后的 N 个交易日窗口。

    `valid` 要求起止都可靠；日历不足 N 天时为 `partial`（end 为 None）；
    起点无法确定时为 `unavailable`。
    """
    from quant.coverage import KNOWN_GAP, VERIFIED, UNVERIFIED

    if horizon <= 0:
        return ForwardWindow(status=UNAVAILABLE, reason="horizon_invalid")
    if not calendar:
        return ForwardWindow(status=UNAVAILABLE, reason="calendar_coverage_unknown")
    if not calendar_version:
        return ForwardWindow(status=UNAVAILABLE, reason="calendar_coverage_unknown")

    days = sorted(d for d in calendar if _parse_day(d) is not None)
    if not days:
        return ForwardWindow(status=UNAVAILABLE, reason="calendar_coverage_unknown",
                             calendar_version=calendar_version)

    anchor = _parse_day(event_date)
    if anchor is None:
        return ForwardWindow(status=UNAVAILABLE, reason="anchor_unparseable",
                             calendar_version=calendar_version)

    first_day = _parse_day(days[0])
    last_day = _parse_day(days[-1])
    if first_day is None or last_day is None:
        return ForwardWindow(status=UNAVAILABLE, reason="calendar_coverage_unknown",
                             calendar_version=calendar_version)

    # fail closed：锚点不在可靠覆盖范围内，一律拒绝，不做平移
    if anchor < first_day:
        return ForwardWindow(status=UNAVAILABLE, reason="calendar_before_anchor",
                             calendar_version=calendar_version)
    if anchor > last_day:
        return ForwardWindow(status=UNAVAILABLE, reason="calendar_after_anchor",
                             calendar_version=calendar_version)

    future = [d for d in days if _parse_day(d) > anchor]
    if not future:
        return ForwardWindow(status=UNAVAILABLE, reason="no_trading_day_after_anchor",
                             calendar_version=calendar_version)

    window_days = future[:horizon]

    # 覆盖校验（D1）：只有整窗落在 verified_complete 区间才允许 valid
    if coverage is None:
        return ForwardWindow(
            status=UNAVAILABLE, reason="calendar_coverage_unknown",
            calendar_version=calendar_version,
        )
    anchor_status = coverage.status_at(event_date)
    if anchor_status == KNOWN_GAP:
        return ForwardWindow(status=UNAVAILABLE, reason="calendar_gap",
                             calendar_version=calendar_version)
    if anchor_status != VERIFIED:
        return ForwardWindow(status=UNAVAILABLE, reason="calendar_unverified",
                             calendar_version=calendar_version)

    if len(window_days) == horizon:
        scoped_version = coverage.verified_version(event_date, window_days[-1], calendar_version)
        if scoped_version:
            return ForwardWindow(
                status=VALID, start=window_days[0], end=window_days[-1],
                length=horizon, calendar_version=scoped_version,
                available_days=len(window_days),
            )
        # 起点可信但整窗未被验证覆盖 → partial，终点留空
        return ForwardWindow(
            status=PARTIAL, start=window_days[0], end=None,
            length=horizon, calendar_version=calendar_version,
            reason="calendar_unverified", available_days=len(window_days),
        )
    # 终点超出日历末端：起点可靠，终点未知 → partial（不得写猜测的 end）
    return ForwardWindow(
        status=PARTIAL, start=window_days[0], end=None,
        length=horizon, calendar_version=calendar_version,
        reason="insufficient_future_days", available_days=len(window_days),
    )
