"""两阶段解析：把 Finding.structured_raw 判定为 A 类（整块拒绝）或 B 类（字段级降级）。

设计依据：docs/FINDING-STRUCTURED-FIELDS-设计.md §2.1 / §8

关键点：
  - 阶段一（contract.py）只原样保存，不做类型约束；
  - 阶段二在这里做**严格类型检查**，禁止隐式转换（"15.0" 不得变 15.0，bool 不得当索引）；
  - A 类整块丢弃 → Finding 退回「没有结构化声明」，**但 Finding 本身不丢**；
  - B 类只降级对应字段，其余合法字段保留。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from agents.contract import Finding

#: FindingStructured 允许的键；出现其他键即 A 类
ALLOWED_KEYS = frozenset(
    {"subject_hint", "predicate", "value", "unit", "measurement_basis",
     "time_window", "window_anchor", "evidence_indexes"}
)

ALLOWED_UNITS = frozenset({"CNY", "pct", "ratio", "count", "days", "none"})

#: 量级区间（超出则标记 value_unit_suspicious，不做数值比较）
_MAGNITUDE = {
    "pct": (-100.0, 1000.0),
    "ratio": (0.0, 1000.0),
    "count": (0.0, 1e18),
    "days": (0.0, 1e6),
    "CNY": (-1e18, 1e18),
}


@dataclass(frozen=True)
class StructureResult:
    """阶段二结果。`structure_check` 三种状态：absent / pass / failed:<rule>。"""

    structure_check: str = "absent"
    subject_hint: str | None = None
    predicate: str | None = None
    value: float | None = None
    unit: str | None = None
    measurement_basis: str | None = None
    time_window: str | None = None
    window_anchor: str | None = None
    evidence_indexes: tuple[int, ...] = ()
    degraded_fields: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    value_unit_suspicious: bool = False

    @property
    def accepted(self) -> bool:
        return self.structure_check in ("absent", "pass")


class _Reject(Exception):
    """A 类：整块拒绝。"""


def _as_str(raw: dict, key: str) -> str | None:
    value = raw.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise _Reject(f"type:{key}")
    return value


def _as_number(raw: dict, key: str) -> float | None:
    value = raw.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        # 严格类型：字符串 "15.0" 不得被转成 15.0
        raise _Reject(f"type:{key}")
    return float(value)


def _as_indexes(raw: dict) -> tuple[int, ...]:
    value = raw.get("evidence_indexes")
    if value is None:
        return ()
    if not isinstance(value, list):
        raise _Reject("type:evidence_indexes")
    out: list[int] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, int):
            raise _Reject("type:evidence_indexes")   # bool 不是索引
        out.append(item)
    return tuple(out)


def _magnitude_ok(value: float, unit: str | None) -> bool:
    if unit is None or unit == "none":
        return True
    low, high = _MAGNITUDE.get(unit, (-math.inf, math.inf))
    return low <= value <= high


def parse_structure(finding: Finding) -> StructureResult:
    """判定 A/B 类并产出可用字段。不读词表、不解析时间窗（由调用方补）。"""
    raw: Any = getattr(finding, "structured_raw", None)

    if raw is None:
        return StructureResult(structure_check="absent")
    if not isinstance(raw, dict):
        # 字符串/数组/数字 → A 类
        return StructureResult(
            structure_check="failed:not_object",
            notes=("structured 不是对象",),
        )

    extra = set(raw) - ALLOWED_KEYS
    if extra:
        return StructureResult(
            structure_check="failed:unknown_fields",
            notes=(f"未知字段: {sorted(extra)}",),
        )

    try:
        subject_hint = _as_str(raw, "subject_hint")
        predicate = _as_str(raw, "predicate")
        value = _as_number(raw, "value")
        unit = _as_str(raw, "unit")
        basis = _as_str(raw, "measurement_basis")
        window = _as_str(raw, "time_window")
        window_anchor = _as_str(raw, "window_anchor")
        indexes = _as_indexes(raw)
    except _Reject as exc:
        return StructureResult(
            structure_check=f"failed:{exc}",
            notes=(f"严格类型检查失败: {exc}",),
        )

    degraded: list[str] = []
    notes: list[str] = []
    suspicious = False

    # --- B 类：unit 非法 → 丢 unit 与 value ---
    if unit is not None and unit not in ALLOWED_UNITS:
        degraded.extend(["unit", "value"])
        notes.append(f"unit 非法: {unit!r}")
        unit = None
        value = None

    # --- B 类：value 非有限 → 只丢 value ---
    if value is not None and not math.isfinite(value):
        degraded.append("value")
        notes.append("value 非有限（NaN/Inf）")
        value = None

    # --- B 类：量级不符 → 保留但标记，禁止参与数值比较 ---
    if value is not None and not _magnitude_ok(value, unit):
        suspicious = True
        notes.append(f"value={value} 与 unit={unit} 量级不符")

    return StructureResult(
        structure_check="pass",
        subject_hint=subject_hint,
        predicate=predicate,
        value=value,
        unit=unit,
        measurement_basis=basis,
        time_window=window,
        window_anchor=window_anchor,
        evidence_indexes=indexes,
        degraded_fields=tuple(degraded),
        notes=tuple(notes),
        value_unit_suspicious=suspicious,
    )


def dedupe_indexes(indexes: tuple[int, ...], *, size: int) -> tuple[tuple[int, ...], tuple[str, ...]]:
    """去重并校验范围。返回 (合法索引, notes)。

    负数/越界 → 丢弃该索引（只影响证据绑定，不影响其他字段）。
    重复 → 去重并记 note（重复引用同一条证据不应让整条 Finding 失效）。
    """
    notes: list[str] = []
    seen: list[int] = []
    for index in indexes:
        if index < 0 or index >= size:
            notes.append(f"index_out_of_range:{index}")
            continue
        if index in seen:
            notes.append(f"duplicate_index_removed:{index}")
            continue
        seen.append(index)
    return tuple(seen), tuple(notes)
