"""受控词表：predicate 的存在性 与 predicate 之间的关系，是两件事。

- `predicate_definition` 管存在性（某个 predicate 是否被承认）；
- `predicate_relation` 管语义关系（两个 predicate 是否同一层次）。

一个 predicate 可以存在于注册表、却没有与任何其他 predicate 建立关系——
不能因为查不到关系就认为它不存在。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class Vocabulary:
    version: str
    definitions: dict[str, str] = field(default_factory=dict)   # predicate -> description
    relations: dict[tuple[str, str], str] = field(default_factory=dict)

    @classmethod
    def load(cls, conn: Any) -> "Vocabulary":
        defs = {
            row["predicate"]: row["description"]
            for row in conn.execute(
                "SELECT predicate, description, vocab_version FROM predicate_definition "
                "WHERE is_active = 1"
            )
        }
        version_row = conn.execute(
            "SELECT MAX(vocab_version) AS v FROM predicate_definition"
        ).fetchone()
        version = (version_row["v"] if version_row else None) or "v1"
        relations = {
            (row["predicate_a"], row["predicate_b"]): row["relation"]
            for row in conn.execute("SELECT predicate_a, predicate_b, relation FROM predicate_relation")
        }
        return cls(version=version, definitions=defs, relations=relations)

    # -- 存在性 -------------------------------------------------------
    def is_known(self, predicate: str) -> bool:
        return predicate in self.definitions

    def lookup(self, candidate: str) -> str | None:
        """把候选（如 Finding.key）映射到已登记的 predicate。

        只做精确匹配。映射不上就是映射不上——**不允许用模糊相似度硬凑**，
        那会把「词表覆盖率不足」伪装成「分类成功」。
        """
        return candidate if self.is_known(candidate) else None

    # -- 关系（对称）---------------------------------------------------
    def relation_of(self, a: str, b: str) -> str:
        """返回 'unrelated' / 'layered' / 'same_dimension' / 'unknown'。

        `unknown` 表示两者中至少有一个不在注册表、或该组合未登记。
        调用方必须把 `unknown` 与 `unrelated` 区别对待：
        unknown 要记进 notes，unrelated 什么都不用做。
        """
        if a == b:
            return "same_dimension"
        if not (self.is_known(a) and self.is_known(b)):
            return "unknown"
        key = (a, b) if a < b else (b, a)
        return self.relations.get(key, "unrelated")

    def registered_pairs(self) -> int:
        return len(self.relations)
