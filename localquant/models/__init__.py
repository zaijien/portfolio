"""LLM 接入层：统一接口、缓存键、供应商适配器（阶段四实现）。"""

from models.base import BaseModel, CallRecord, ModelResponse, PromptVersion, cache_key

__all__ = ["BaseModel", "CallRecord", "ModelResponse", "PromptVersion", "cache_key"]
