"""时间窗解析：绝对区间与相对窗口（Nd）都要落到确定结果。

设计依据：docs/FINDING-STRUCTURED-FIELDS-设计.md §10

四条硬规则：
  1. 相对窗口以 task.as_of 为锚点，**禁止使用系统时间**；
  2. as_of 必须带时区，解析前先转 Asia/Shanghai 再取日期；
  3. Nd 是**交易日**，且**包含锚点日**；非交易日回退到前一交易日并记 anchor_adjusted；
  4. resolved_window 落库后即为唯一权威，不再重新解释原始 "5d"。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone

try:  # pragma: no cover - 取决于环境是否装了 tzdata
    from zoneinfo import ZoneInfo

    _SHANGHAI = ZoneInfo("Asia/Shanghai")
except Exception:  # pragma: no cover
    _SHANGHAI = timezone(timedelta(hours=8), name="Asia/Shanghai")

_CN_TZ = _SHANGHAI


@dataclass(frozen=True)
class ResolvedWindow:
    start: str
    end: str
    anchor: str
    calendar_id: str
    calendar_version: str
    inclusive: str = "both"

    def as_dict(self) -> dict[str, str]:
        return asdict(self)


class WindowError(ValueError):
    """时间窗无法解析（缺时区、格式非法、无交易日历等）。"""


def _parse_as_of(as_of: str) -> datetime:
    try:
        moment = datetime.fromisoformat(as_of)
    except ValueError as exc:
        raise WindowError(f"as_of 不是 ISO 8601: {as_of!r}") from exc
    if moment.tzinfo is None or moment.tzinfo.utcoffset(moment) is None:
        raise WindowError("as_of 缺少时区，拒绝解析（不猜默认时区）")
    return moment.astimezone(_CN_TZ)


def _parse_anchor(anchor: str) -> datetime:
    """锚点可以是带时区的时间戳，也可以是纯日期（按上海时区当日 00:00 处理）。"""
    try:
        moment = datetime.fromisoformat(anchor)
    except ValueError as exc:
        raise WindowError(f"anchor 不是 ISO 8601: {anchor!r}") from exc
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=_CN_TZ)
    return moment


def _previous_trading_day(day: date, calendar: list[date]) -> date | None:
    for candidate in reversed(calendar):
        if candidate <= day:
            return candidate
    return None


def _trading_days_between(calendar: list[date], start: date, end: date) -> list[date]:
    return [d for d in calendar if start <= d <= end]


def resolve_window(
    text: str,
    *,
    as_of: str,
    calendar: list[str],
    calendar_id: str = "SSE",
    calendar_version: str = "v1",
    anchor: str | None = None,
    coverage=None,
) -> tuple[ResolvedWindow | None, tuple[str, ...]]:
    """返回 (window, notes)。无法解析时返回 (None, notes)。

    `calendar` 为交易日历（ISO 日期字符串，必须升序），用于相对窗口与锚点回退。
    """
    notes: list[str] = []
    days = sorted(datetime.fromisoformat(d).date() for d in calendar)

    if "/" in text:
        parts = text.split("/")
        if len(parts) != 2:
            return None, ("window_unparsable",)
        try:
            start = datetime.fromisoformat(parts[0].strip()).date()
            end = datetime.fromisoformat(parts[1].strip()).date()
        except ValueError:
            return None, ("window_unparsable",)
        if start > end:
            return None, ("window_unparsable",)
        moment = _parse_as_of(as_of)
        return ResolvedWindow(
            start=start.isoformat(),
            end=end.isoformat(),
            anchor=moment.isoformat(),
            calendar_id=calendar_id,
            calendar_version=calendar_version,
        ), ()

    forward = text.startswith("+")
    body = text[1:] if forward else text

    if forward and body.endswith("d") and body[:-1].isdigit():
        # 前向窗口统一委托 quant.windows：全系统只此一处实现「事件日→未来 N 日」
        from quant.windows import forward_window

        count = int(body[:-1])
        moment = _parse_as_of(as_of)
        anchor_value = anchor if anchor is not None else as_of
        try:
            anchor_moment = _parse_anchor(str(anchor_value))
        except WindowError:
            return None, ("anchor_unresolved",)
        if anchor_moment > moment:
            return None, ("anchor_after_as_of",)

        result = forward_window(
            event_date=anchor_moment.astimezone(_CN_TZ).date().isoformat(),
            horizon=count,
            calendar=calendar,
            calendar_version=calendar_version,
            coverage=coverage,
        )
        if result.status != "valid":
            reason = result.reason or "window_unresolved"
            if result.status == "partial":
                # 起点可靠但终点不可知：仍给出窗口对象，end 留空
                return ResolvedWindow(
                    start=result.start, end="", anchor=anchor_moment.isoformat(),
                    calendar_id=calendar_id, calendar_version=calendar_version,
                ), (reason,)
            return None, (reason,)
        return ResolvedWindow(
            start=result.start, end=result.end, anchor=anchor_moment.isoformat(),
            calendar_id=calendar_id, calendar_version=result.calendar_version,
        ), tuple(notes)

    if body.endswith("d") and body[:-1].isdigit():
        count = int(body[:-1])
        if count <= 0:
            return None, ("window_unparsable",)

        moment = _parse_as_of(as_of)
        # 锚点：显式给出（如公告发布日）时用它，否则用 as_of。
        # **不允许把未来信息纳入历史分析**：锚点晚于 as_of 直接判不可用。
        if anchor is not None:
            try:
                anchor_moment = _parse_anchor(anchor)
            except WindowError:
                return None, ("anchor_unresolved",)
            if anchor_moment > moment:
                return None, ("anchor_after_as_of",)
        else:
            anchor_moment = moment

        anchor_day = anchor_moment.astimezone(_CN_TZ).date()
        if not days:
            return None, ("calendar_empty",)

        if forward:
            eligible = [d for d in days if d >= anchor_day]
        else:
            eligible = [d for d in days if d <= anchor_day]

        if not eligible:
            return None, ("anchor_before_calendar" if not forward else "anchor_after_calendar",)

        if anchor_day not in eligible:
            # 锚点本身不是交易日：向后窗口回退到前一交易日，向前窗口顺延到后一交易日
            if forward:
                anchor_day = eligible[0]
            else:
                fallback = _previous_trading_day(anchor_day, days)
                if fallback is None:
                    return None, ("anchor_before_calendar",)
                anchor_day = fallback
                eligible = [d for d in days if d <= anchor_day]
            notes.append("anchor_adjusted")

        if len(eligible) < count:
            return None, ("insufficient_trading_days",)
        window_days = eligible[:count] if forward else eligible[-count:]
        if coverage is not None and coverage.manifest_version >= 4:
            scoped_version = coverage.verified_version(
                window_days[0].isoformat(), anchor_moment.astimezone(_CN_TZ).date().isoformat(),
                calendar_version,
            )
            if scoped_version is None:
                return None, ("calendar_unverified",)
            calendar_version = scoped_version
        return ResolvedWindow(
            start=window_days[0].isoformat(),
            end=window_days[-1].isoformat(),
            anchor=anchor_moment.isoformat(),
            calendar_id=calendar_id,
            calendar_version=calendar_version,
        ), tuple(notes)

    return None, ("window_unparsable",)


def _normalize(window) -> dict | None:
    if window is None:
        return None
    if isinstance(window, ResolvedWindow):
        return window.as_dict()
    if isinstance(window, dict):
        return dict(window)
    raise WindowError(f"未支持的时间窗类型: {type(window).__name__}")


# ---------------------------------------------------------------------------
# 窗口比较：五态
# ---------------------------------------------------------------------------

EXACT_MATCH = "exact_match"
WINDOW_OVERLAP = "window_overlap"
DISJOINT = "disjoint"
UNAVAILABLE = "unavailable"
CALENDAR_MISMATCH = "calendar_mismatch"

#: 只有这个状态允许进入冲突判定
COMPARABLE_STATES = frozenset({EXACT_MATCH})

#: 旧原因码 → 新状态。注意 window_mismatch **不能**一律映射为 disjoint：
#: 旧实现把「日期不同」和「日历版本不同」都归到它，必须按新逻辑重新判定。
LEGACY_REASON_MAP = {
    "window_unresolved": UNAVAILABLE,
    "window_parsable_failure": UNAVAILABLE,
}


def window_match(a, b) -> str:
    """比较两个窗口，返回五态之一。

    判定顺序：**先比日历版本，再比区间**。
    版本不同直接返回 calendar_mismatch，不再看日期——它不是「没有重叠」，
    而是「当前无法保证两个区间具有相同的比较语义」。
    """
    left, right = _normalize(a), _normalize(b)
    if left is None or right is None:
        return UNAVAILABLE

    # 先确认窗口本身可读；读不出来就是 unavailable，与版本无关
    try:
        left_start = date.fromisoformat(str(left["start"]))
        left_end = date.fromisoformat(str(left["end"]))
        right_start = date.fromisoformat(str(right["start"]))
        right_end = date.fromisoformat(str(right["end"]))
    except (KeyError, ValueError):
        return UNAVAILABLE

    left_version = left.get("calendar_version")
    right_version = right.get("calendar_version")
    if left.get("calendar_id") and right.get("calendar_id") and left["calendar_id"] != right["calendar_id"]:
        return CALENDAR_MISMATCH
    # 两侧都缺版本视为旧数据（同为未知，可比）；只有一侧缺则无法确认版本一致
    if left_version != right_version:
        if left_version is not None or right_version is not None:
            return CALENDAR_MISMATCH

    # 只比较这四个键：window_length / anchor 等是派生或构造信息，不参与匹配（F1）
    def _cmp_key(window: dict) -> tuple:
        return (
            window.get("start"),
            window.get("end"),
            window.get("inclusive", "both"),
            window.get("calendar_version"),
        )

    if _cmp_key(left) == _cmp_key(right):
        return EXACT_MATCH

    # 老数据可能没有 inclusive，按闭区间处理
    if left.get("inclusive", "both") != right.get("inclusive", "both"):
        return DISJOINT
    if left_start <= right_end and right_start <= left_end:
        return WINDOW_OVERLAP
    return DISJOINT
