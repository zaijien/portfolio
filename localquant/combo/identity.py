"""身份计算：证据 ID、绑定 ID、规范化。

设计依据：docs/FINDING-STRUCTURED-FIELDS-设计.md §4 / §5

三条硬规则：
  1. `evidence_id` **不含 subtask_id**——同一段原文被不同 Agent 引用时必须是同一条证据；
  2. 哈希输入用**固定顺序的规范化 JSON 数组**，不用分隔符拼接（否则字段含 `|` 会歧义）；
  3. 规范化/身份口径都带版本号，且版本号写进哈希输入，避免实现变更导致 ID 静默漂移。

版本含义：
  ev1_      整个 ID 编码方案（前缀、字段顺序、序列化方式）；变更需升 ev2_ 且新旧不可混用
  norm_v1   文本引文的规范化口径
  raw_v1    行情/原始数据证据的身份口径
  calc_v1   计算证据的身份口径
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import unicodedata
from typing import Any

SCHEME = "ev1"
NORM_V = "norm_v1"
RAW_V = "raw_v1"
CALC_V = "calc_v1"
BIND_V = "bind_v1"

MAX_DEPTH = 16
_ZERO_WIDTH = re.compile("[\u200b-\u200d\ufeff]")
_WS = re.compile(r"\s+")


class IdentityError(ValueError):
    """输入不满足身份计算的前提（如非有限数值、非法 params）。"""


# ---------------------------------------------------------------------------
# 规范化
# ---------------------------------------------------------------------------


def normalize_v1(quote: str) -> str:
    """文本引文规范化：NFC → 去零宽 → 空白折叠 → 去首尾。

    保留标点、大小写与数字原样（不做大小写折叠、不删标点）。
    """
    if not isinstance(quote, str):
        raise IdentityError(f"quote 必须是 str，得到 {type(quote).__name__}")
    text = unicodedata.normalize("NFC", quote)
    text = _ZERO_WIDTH.sub("", text)
    text = text.replace("\u3000", " ").replace("\t", " ").replace("\r\n", " ").replace("\n", " ")
    text = _WS.sub(" ", text)
    return text.strip()


def _check_value(value: Any, depth: int) -> None:
    if depth > MAX_DEPTH:
        raise IdentityError(f"params 嵌套超过 {MAX_DEPTH} 层")
    if value is None or isinstance(value, (bool, str)):
        return
    if isinstance(value, int):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise IdentityError(f"params 含非有限浮点：{value!r}")
        return
    if isinstance(value, list):
        for item in value:
            _check_value(item, depth + 1)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise IdentityError(f"params 的 key 必须是 str，得到 {type(key).__name__}")
            _check_value(item, depth + 1)
        return
    raise IdentityError(f"params 含不支持的类型：{type(value).__name__}")


def canonical_params(params: Any) -> str:
    """把参数序列化成确定性字符串（作为哈希输入的一格）。"""
    _check_value(params, 0)

    def encode(value: Any) -> Any:
        if isinstance(value, float):
            # 1 与 1.0 归一：%.10g 后若不含小数点/指数则输出整数
            text = f"{value:.10g}"
            if "." not in text and "e" not in text and "E" not in text:
                return int(text)
            return float(text)
        if isinstance(value, dict):
            return {key: encode(value[key]) for key in sorted(value)}
        if isinstance(value, list):
            return [encode(item) for item in value]
        return value

    return json.dumps(encode(params), ensure_ascii=False, separators=(",", ":"))


# ---------------------------------------------------------------------------
# 哈希
# ---------------------------------------------------------------------------


def _canonical_bytes(cells: list[Any]) -> bytes:
    return json.dumps(cells, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def canonical_hash(cells: list[Any]) -> str:
    """固定顺序数组的 SHA-256（完整 64 位十六进制）。"""
    return hashlib.sha256(_canonical_bytes(cells)).hexdigest()


def quote_hash(quote: str) -> str:
    return canonical_hash([NORM_V, normalize_v1(quote)])


# ---------------------------------------------------------------------------
# 三类证据身份（均不含 subtask_id）
# ---------------------------------------------------------------------------


def text_evidence_id(*, source_url: str, quote: str, locator: str) -> str:
    return f"{SCHEME}_t_" + canonical_hash([NORM_V, source_url, normalize_v1(quote), locator])


def raw_data_evidence_id(*, dataset: str, data_version: str, record_key: str) -> str:
    return f"{SCHEME}_r_" + canonical_hash([RAW_V, dataset, data_version, record_key])


def computed_evidence_id(
    *, method_version: str, params: Any, input_evidence_ids: list[str]
) -> str:
    """计算证据的身份。

    **不对结果数值哈希**：两个不同过程可能得到同一个数字，
    但它们的来源与可复现性不同。身份来自方法与输入，而不是输出。
    """
    return f"{SCHEME}_c_" + canonical_hash(
        [CALC_V, method_version, canonical_params(params), sorted(input_evidence_ids)]
    )


def binding_id(*, subtask_id: str, claim_id: str, evidence_id: str, index_at_binding: int) -> str:
    return f"{SCHEME}_b_" + canonical_hash(
        [BIND_V, subtask_id, claim_id, evidence_id, str(index_at_binding)]
    )
