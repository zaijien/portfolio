"""LLM 统一接口（V1.1 §8.4）。

阶段一只定义接口与缓存键规则，不实现任何供应商适配器。

两条设计要点：
- 所有调用必须经过统一入口，以便记录 run（成本、延迟、token、prompt 版本）。
- 缓存键包含 prompt_hash + model + model_version + input_hash + schema_version。
  少任何一项，都会把「模型升级」误判成「prompt 变好」，或反之。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol, TypeVar

from pydantic import BaseModel as PydanticModel

from agents.schemas import AnalysisContext

T = TypeVar("T", bound=PydanticModel)


@dataclass(frozen=True)
class PromptVersion:
    """带版本的 prompt。版本号与内容 hash 都要记录，缺一无法归因。"""

    prompt_id: str
    version: str
    template: str
    params: dict[str, object] = field(default_factory=dict)

    @property
    def template_hash(self) -> str:
        payload = json.dumps(
            {"template": self.template, "params": self.params},
            ensure_ascii=False,
            sort_keys=True,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ModelResponse:
    text: str
    model_id: str
    model_version: str | None
    tokens_in: int | None
    tokens_out: int | None
    cost_usd: float | None
    latency_ms: int
    cache_hit: bool
    raw_output_path: str | None = None
    #: 推理模型用于"思考"的 token，已包含在 tokens_out 内。
    #: 单独记录是为了说明「便宜模型也可能被思考吃掉预算」。
    reasoning_tokens: int | None = None
    #: 尝试次数：首次为 1，每次因 schema 校验失败重试 +1
    attempts: int = 1
    #: 每次尝试的原始输出（含被校验打回的）。
    #: 只保存最终通过版本会低估模型的原始错误率——首次输出长什么样，本身就是研究数据。
    raw_attempts: tuple[str, ...] = ()


def cache_key(
    *,
    prompt: PromptVersion,
    model_id: str,
    model_version: str | None,
    input_hash: str,
    schema_version: str,
) -> str:
    """调用缓存的键。任何一项参与决策的输入变化都必须改变键。"""
    payload = json.dumps(
        {
            "prompt_id": prompt.prompt_id,
            "prompt_version": prompt.version,
            "template_hash": prompt.template_hash,
            "model_id": model_id,
            "model_version": model_version,
            "input_hash": input_hash,
            "schema_version": schema_version,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class BaseModel(Protocol):
    """供应商适配器必须实现的接口。

    签名里的 `document` 是显式参数而不是塞进 params：原文是分析的主输入，
    藏进字典会让「模型到底看到了什么」变得不可追溯。

    命名沿用方案原文；注意它与 pydantic.BaseModel 无关（后者在本文件以 PydanticModel 别名引入）。
    """

    model_id: str
    model_version: str | None

    def analyze(
        self,
        prompt: PromptVersion,
        ctx: AnalysisContext,
        document: str,
        schema: type[T],
    ) -> tuple[T, ModelResponse]:
        """返回 (通过 schema 校验的对象, 调用记录)。

        校验失败应抛出异常，由适配器内部重试或由调用方判定失败。
        """
        ...

    def cost_estimate(self, prompt: PromptVersion, ctx: AnalysisContext) -> float:
        """单次调用的成本上界估计（美元），用于事前预算拦截。"""
        ...


@dataclass(frozen=True)
class CallRecord:
    """一次调用的完整留痕，可直接映射到 run 表。"""

    run_id: str
    agent: str
    model_id: str
    model_version: str | None
    prompt: PromptVersion
    data_version: str
    as_of: datetime
    input_ref: str
    response: ModelResponse
    status: str = "success"
