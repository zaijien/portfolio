"""时间精度的置信度上限规则（§4.2）。

这是 Python 侧的单一事实来源；SQL 侧的 CHECK 约束必须与之一致。
二者的一致性由 tests/test_schema_constraints.py 中的边界测试强制保证——
任何一侧被改动而另一侧未同步，测试会失败。

注意：这里不存"数据可不可信"，而是存"可成交窗口是否已知"。
    minute  -> 可定位到发布时刻之后的第一个可交易时点
    day     -> 只能悲观假设为收盘后公开，最早次日开盘成交
    unknown -> 无法判断，不得进入回测样本
"""

from __future__ import annotations

import re
from datetime import datetime

PRECISION_MINUTE = "minute"
PRECISION_DAY = "day"
PRECISION_UNKNOWN = "unknown"

PRECISION_LEVELS: tuple[str, ...] = (PRECISION_MINUTE, PRECISION_DAY, PRECISION_UNKNOWN)

#: 每种精度的置信度上限。minute 也不允许 1.0——发布时刻本身仍有抓取误差。
CONFIDENCE_CAP: dict[str, float] = {
    PRECISION_MINUTE: 0.95,
    PRECISION_DAY: 0.50,
    PRECISION_UNKNOWN: 0.0,
}

#: 允许进入回测样本的精度（unknown 一律排除）
BACKTESTABLE_PRECISIONS: frozenset[str] = frozenset({PRECISION_MINUTE, PRECISION_DAY})


class PrecisionRuleError(ValueError):
    """时间精度与置信度、发布时间之间的矛盾。"""


def cap_for(precision: str) -> float:
    try:
        return CONFIDENCE_CAP[precision]
    except KeyError:
        raise PrecisionRuleError(f"未知的时间精度: {precision!r}，允许值 {PRECISION_LEVELS}") from None


def check(precision: str, confidence: float, publish_time: str | None) -> None:
    """校验三者是否自洽。不合法则抛 PrecisionRuleError。

    与 001_core_tables.sql 中的 event CHECK 约束语义完全等价。
    """
    cap = cap_for(precision)

    if not isinstance(confidence, (int, float)):
        raise PrecisionRuleError(f"timestamp_confidence 必须是数值，得到 {type(confidence).__name__}")
    if confidence < 0 or confidence > 1:
        raise PrecisionRuleError(f"timestamp_confidence 必须在 [0, 1]，得到 {confidence}")
    if confidence > cap:
        raise PrecisionRuleError(
            f"精度 {precision!r} 的置信度上限为 {cap}，得到 {confidence}。"
            "精度不足却声称高置信度是最危险的数据状态。"
        )

    if precision == PRECISION_MINUTE and publish_time is None:
        raise PrecisionRuleError("minute 精度必须提供 publish_time")

    if precision == PRECISION_DAY and publish_time is not None:
        raise PrecisionRuleError(
            "day 精度不得携带精确时刻：能给出准确时刻就应标 minute，"
            "否则说明该时刻是从日期补造出来的（ADR-001 决策 2）"
        )

    if precision == PRECISION_UNKNOWN:
        if confidence != 0:
            raise PrecisionRuleError("unknown 精度的置信度必须为 0.0")
        if publish_time is not None:
            raise PrecisionRuleError(
                "unknown 精度必须把 publish_time 留空：无法判断的公开时间不得用任意时刻填充"
                "（ADR-001 决策 2）"
            )


def is_backtestable(precision: str) -> bool:
    return precision in BACKTESTABLE_PRECISIONS


def is_same_statistical_stratum(a: str, b: str) -> bool:
    """两种精度是否可以放在同一统计口径里比较。

    只有当两者都低于/等于同一个可信层级时才可以。minute 与 day 绝不可混统（§12.2）。
    """
    return a == b


# ---------------------------------------------------------------------------
# 字段格式校验（DB-001 F1 / F5）
#
# 与 002_hardening.sql 中的 CHECK 同源。刻意的不对称：
#   SQL 只验证「形状」（长度 + 位置 + 数字性），因为 SQLite 无法判断 2 月 30 日；
#   Python 额外验证「能被解析成真实时间」，因此比 SQL 更严。
# 方向是对的：Python 是唯一写入口，数据库是兜底。数据库放过、Python 拦住的组合
# 是允许的；反过来（Python 放过、数据库拦住）说明写入口有洞，测试会盯住这一侧。
# ---------------------------------------------------------------------------

_ISO_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+08:00$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_STOCK_CODE_RE = re.compile(r"^\d{6}$")

ISO_TS_LENGTH = 25
DATE_LENGTH = 10
SHA256_LENGTH = 64


def is_valid_iso_ts(value: str) -> bool:
    """形状合法，且能解析为真实时刻。"""
    if not isinstance(value, str) or len(value) != ISO_TS_LENGTH:
        return False
    if not _ISO_TS_RE.match(value):
        return False
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def is_valid_date(value: str) -> bool:
    if not isinstance(value, str) or len(value) != DATE_LENGTH:
        return False
    if not _DATE_RE.match(value):
        return False
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        return False
    return True


def is_valid_stock_code(value: str) -> bool:
    """A 股代码统一为 6 位数字。

    `600000` / `sh600000` / `600000.SH` 若允许混存，同一只股票会被当成三只，
    所有按标的聚合的统计都会失真（DB-001 F5）。
    """
    return isinstance(value, str) and bool(_STOCK_CODE_RE.match(value))


def check_record_fields(
    *,
    stock_code: str,
    event_time: str | None,
    publish_time: str | None,
    ingest_time: str,
    raw_sha256: str,
) -> None:
    """写入前的字段格式总校验。任何一项不合法都抛 ValueError。"""
    if not is_valid_stock_code(stock_code):
        raise ValueError(f"stock_code 必须是 6 位数字，得到 {stock_code!r}")
    for label, value in (("event_time", event_time), ("publish_time", publish_time)):
        if value is not None and not is_valid_iso_ts(value):
            raise ValueError(f"{label} 必须是 'YYYY-MM-DDTHH:MM:SS+08:00' 形式，得到 {value!r}")
    if not is_valid_iso_ts(ingest_time):
        raise ValueError(f"ingest_time 格式非法: {ingest_time!r}")
    if len(raw_sha256) != SHA256_LENGTH:
        raise ValueError(f"raw_sha256 必须是 64 位十六进制串，得到长度 {len(raw_sha256)}")
