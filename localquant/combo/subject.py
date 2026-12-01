"""主体解析：把 Agent 给的 `subject_hint` 解析成系统内唯一的 instrument_id。

为什么需要它：
任务级 `subject_instrument_id` 是**单一值**，无法表达「同一任务里 market 讲指数、
news 讲个股」。若强行共用一个值，两条不同标的的判断会被当成同一对象比较，
制造出并不存在的冲突（正是设计 §2.3 与 ADR-007 反复强调的坑）。

三条硬规则：
  1. 只认 hint，**不回落到任务级 subject，也不用 event:<id> 兜底**；
  2. 只有解析到**唯一**标的才写入 subject_id；
  3. 歧义（如 000001 既是上证指数又是平安银行代码）一律判失败，不猜。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from quant import securities

#: 解析状态
STATUS_RESOLVED = "resolved"
STATUS_NO_HINT = "no_hint"
STATUS_NOT_FOUND = "not_found"
STATUS_AMBIGUOUS = "ambiguous"
STATUS_INVALID = "invalid_hint"


@dataclass(frozen=True)
class SubjectResolution:
    subject_id: str | None
    status: str
    hint: str | None = None
    reason: str | None = None

    @property
    def resolved(self) -> bool:
        return self.subject_id is not None


class SubjectResolver(Protocol):
    def __call__(self, hint: str | None) -> SubjectResolution: ...


class NullSubjectResolver:
    """不解析任何主体（默认用于不需要主体的场景与部分测试）。"""

    def __call__(self, hint: str | None) -> SubjectResolution:
        if not hint:
            return SubjectResolution(None, STATUS_NO_HINT)
        return SubjectResolution(None, STATUS_NOT_FOUND, hint, "resolver 未配置")


class DbSubjectResolver:
    """基于 security / instrument 表的解析器。

    解析顺序：
      1. hint 精确等于 security.instrument_id
      2. 按 ticker 在 security 查，恰好一条 → 采用
      3. 多条 → 歧义，失败（不猜类型/交易所）
      4. 零条 → 查 instrument.stock_code 得到 board，推出 instrument_id 后回查 security
    """

    def __init__(self, conn: Any) -> None:
        self._conn = conn

    def __call__(self, hint: str | None) -> SubjectResolution:
        if hint is None or not str(hint).strip():
            return SubjectResolution(None, STATUS_NO_HINT)
        text = str(hint).strip()

        # 1) 直接给的是内部身份
        row = self._conn.execute(
            "SELECT instrument_id FROM security WHERE instrument_id = ?", (text,)
        ).fetchone()
        if row is not None:
            return SubjectResolution(row["instrument_id"], STATUS_RESOLVED, text)

        # 2/3) 当成 ticker，跨类型查
        rows = self._conn.execute(
            "SELECT instrument_id, instrument_type FROM security WHERE ticker = ?", (text,)
        ).fetchall()
        if len(rows) == 1:
            return SubjectResolution(rows[0]["instrument_id"], STATUS_RESOLVED, text)
        if len(rows) > 1:
            found = [r["instrument_id"] for r in rows]
            return SubjectResolution(
                None, STATUS_AMBIGUOUS, text,
                f"ticker={text!r} 对应多个标的: {found}；必须给出 instrument_id",
            )

        # 4) 用 instrument 表补板块信息，但最终仍要求 security 已登记
        inst = self._conn.execute(
            "SELECT stock_code, board FROM instrument WHERE stock_code = ?", (text,)
        ).fetchone()
        if inst is not None and inst["board"]:
            try:
                candidate = securities.stock_instrument_id(inst["board"], inst["stock_code"])
            except ValueError:
                candidate = None
            if candidate:
                row = self._conn.execute(
                    "SELECT instrument_id FROM security WHERE instrument_id = ?", (candidate,)
                ).fetchone()
                if row is not None:
                    return SubjectResolution(row["instrument_id"], STATUS_RESOLVED, text)

        return SubjectResolution(None, STATUS_NOT_FOUND, text, f"未登记的标的: {text!r}")
