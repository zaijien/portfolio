"""Agent 层：输出契约与事件分类学。

阶段一/二只定义契约，不实现任何 Agent 逻辑（V1.1 §9）。
"""

from agents.taxonomy import TAXONOMY_VERSION, EventType, Polarity

__all__ = ["TAXONOMY_VERSION", "EventType", "Polarity"]
