"""DeepSeek 适配器（阶段四默认模型：deepseek-flash）。

实测约束（2026-11-17，见 logs/api-probe）：
  - 模型 id：`deepseek-flash`（DeepSeek-V4.1-Flash）、`deepseek-v4-pro`（DeepSeek-V4-Pro）
  - **推理模型**：completion_tokens 里大比例是 reasoning_tokens，max_tokens 给小了会返回空内容
  - `response_format={"type":"json_schema"}` 不可用（400），只有 `json_object`
    → 结构化不能靠服务端强约束，必须靠 prompt + Pydantic 校验 + 失败重试

因此本适配器把「校验」当成一等公民：校验失败会把错误信息回灌给模型重试，
而不是把脏结果放行。
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, TypeVar

import httpx
from pydantic import ValidationError

from agents.schemas import AnalysisContext, EventAnalysisDraft
from models.base import ModelResponse, PromptVersion, cache_key
from models.pricing import estimate_cost

T = TypeVar("T")

DEFAULT_BASE_URL = "https://api.deepseek.com"
PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"

_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)


class ModelCallError(RuntimeError):
    """模型调用失败或输出始终无法通过校验。"""


class ModelOutputError(ModelCallError):
    """Validation failed after receiving one or more provider responses."""

    def __init__(self, message: str, raw_attempts: tuple[str, ...]) -> None:
        super().__init__(message)
        self.raw_attempts = raw_attempts


@dataclass
class PromptParts:
    system: str
    user: str


def load_prompt(prompt_id: str, version: str) -> PromptVersion:
    path = PROMPTS_DIR / f"{prompt_id}.{version}.md"
    if not path.exists():
        raise FileNotFoundError(f"找不到 prompt 文件: {path}")
    return PromptVersion(prompt_id=prompt_id, version=version, template=path.read_text(encoding="utf-8"))


def parse_template(template: str) -> PromptParts:
    if "## SYSTEM" not in template or "## USER" not in template:
        raise ValueError("prompt 模板必须包含 '## SYSTEM' 与 '## USER' 两段")
    system, _, rest = template.partition("## USER")
    system = system.split("## SYSTEM", 1)[1]
    return PromptParts(system=system.strip(), user=rest.strip())


def strip_fences(text: str) -> str:
    return _FENCE.sub("", text.strip()).strip()


_VAR = re.compile(r"\{([a-z_][a-z0-9_]*)\}")


def render_prompt(template: str, variables: dict[str, str]) -> str:
    """只替换已知的 {name} 占位符。

    不能用 str.format：prompt 里含 JSON 示例，大括号会被当成占位符而报 KeyError。
    也不能静默放过未知占位符——那会让「变量忘了传」变成模型收到字面量 {as_of}。
    """
    missing: list[str] = []

    def replace(match: re.Match[str]) -> str:
        key = match.group(1)
        if key not in variables:
            missing.append(key)
            return match.group(0)
        return str(variables[key])

    rendered = _VAR.sub(replace, template)
    if missing:
        raise KeyError(f"prompt 模板缺少变量: {sorted(set(missing))}")
    return rendered


class DeepSeekAdapter:
    """实现 BaseModel 协议。模型名不写死在业务逻辑里，只存在于实例属性。"""

    def __init__(
        self,
        *,
        api_key: str,
        model_id: str,
        base_url: str = DEFAULT_BASE_URL,
        model_version: str | None = None,
        timeout: float = 300.0,
        max_tokens: int = 8000,
        temperature: float = 0.0,
        max_repairs: int = 2,
        pricing: dict[str, dict] | None = None,
        cache_dir: Path | None = None,
        transport: httpx.BaseTransport | None = None,
        thinking: str = "enabled",
        reasoning_effort: str = "low",
    ) -> None:
        if not api_key:
            raise ValueError("缺少 API key")
        self.model_id = model_id
        self.model_version = model_version
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._max_tokens = max_tokens
        self._temperature = temperature
        self._max_repairs = max_repairs
        self._pricing = pricing or {}
        self._cache_dir = cache_dir
        self._transport = transport
        self.thinking = thinking
        self.reasoning_effort = reasoning_effort
        if cache_dir is not None:
            cache_dir.mkdir(parents=True, exist_ok=True)

    # -- 缓存 ---------------------------------------------------------
    def _cache_read(self, key: str) -> dict[str, Any] | None:
        if self._cache_dir is None:
            return None
        path = self._cache_dir / f"{key}.json"
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None

    def _cache_write(self, key: str, payload: dict[str, Any]) -> None:
        if self._cache_dir is None:
            return
        (self._cache_dir / f"{key}.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )

    # -- 主流程 -------------------------------------------------------
    def analyze(
        self,
        prompt: PromptVersion,
        ctx: AnalysisContext,
        document: str,
        schema: type[T],
        *,
        template_vars: dict[str, str] | None = None,
        post_validate: "Callable[[T], list[str]] | None" = None,
    ) -> tuple[T, ModelResponse]:
        parts = parse_template(prompt.template)
        variables = {"document": document, **(template_vars or {})}
        user_text = render_prompt(parts.user, variables)

        key = cache_key(
            prompt=prompt,
            model_id=self.model_id,
            model_version=self.model_version,
            input_hash=hashlib.sha256(user_text.encode("utf-8")).hexdigest(),
            schema_version=schema.__name__,
        )
        cached = self._cache_read(key)
        if cached is not None:
            validated = schema.model_validate(cached["payload"])
            return validated, ModelResponse(
                text=cached["text"],
                model_id=self.model_id,
                model_version=self.model_version,
                tokens_in=None,
                tokens_out=None,
                cost_usd=None,
                latency_ms=0,
                cache_hit=True,
            )

        messages: list[dict[str, str]] = [
            {"role": "system", "content": parts.system},
            {"role": "user", "content": user_text},
        ]

        tokens_in = 0
        tokens_out = 0
        reasoning = 0
        attempt_texts: list[str] = []
        started = time.monotonic()
        last_error: Exception | None = None
        attempts = 0

        for attempt in range(1, self._max_repairs + 2):
            attempts = attempt
            payload = self._request(messages)
            usage = payload.get("usage") or {}
            tokens_in += int(usage.get("prompt_tokens") or 0)
            tokens_out += int(usage.get("completion_tokens") or 0)
            reasoning += int((usage.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0)

            raw_text = payload["choices"][0]["message"].get("content") or ""
            attempt_texts.append(raw_text)
            text = strip_fences(raw_text)
            if not text:
                last_error = ModelCallError(
                    "模型返回空内容：completion 预算可能被 reasoning 全部消耗，需提高 max_tokens"
                )
                messages.extend([
                    {"role": "assistant", "content": ""},
                    {"role": "user", "content": "你上一条没有输出任何内容。请直接输出要求的 JSON。"},
                ])
                continue

            try:
                raw = json.loads(text)
            except json.JSONDecodeError as exc:
                last_error = exc
                messages.extend([
                    {"role": "assistant", "content": text},
                    {"role": "user", "content":
                     f"上面不是合法 JSON（{exc}）。请只输出一个合法 JSON 对象，不要任何其他文字。"},
                ])
                continue

            try:
                validated = schema.model_validate(raw)
            except ValidationError as exc:
                last_error = exc
                # 把校验错误回灌，让模型自我修正——这是 json_schema 不可用时的替代方案
                messages.extend([
                    {"role": "assistant", "content": text},
                    {"role": "user", "content":
                     "上面的 JSON 未通过校验，请修正后重新输出完整 JSON（不要只给补丁）：\n"
                     + json.dumps(exc.errors(include_url=False), ensure_ascii=False, default=str)},
                ])
                continue

            # 语义级校验（如「引文能否在原文定位」）由调用方提供，同样走纠正回灌
            if post_validate is not None:
                problems = post_validate(validated)
                if problems:
                    last_error = ModelCallError("; ".join(problems)[:400])
                    messages.extend([
                        {"role": "assistant", "content": text},
                        {"role": "user", "content":
                         "上面的输出存在以下问题，必须修正后重新输出完整 JSON：\n- "
                         + "\n- ".join(problems)},
                    ])
                    continue

            latency_ms = int((time.monotonic() - started) * 1000)
            response = ModelResponse(
                text=text,
                model_id=self.model_id,
                model_version=self.model_version,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                cost_usd=estimate_cost(self._pricing, self.model_id, tokens_in, tokens_out),
                latency_ms=latency_ms,
                cache_hit=False,
                reasoning_tokens=reasoning,
                attempts=attempts,
                raw_attempts=tuple(attempt_texts),
            )
            self._cache_write(
                key,
                {"text": text, "payload": validated.model_dump(mode="json"), "attempts": attempts},
            )
            return validated, response

        raise ModelOutputError(
            f"{self.model_id} 在 {attempts} 次尝试后仍未产出通过校验的输出。最后一次错误: {last_error}",
            tuple(attempt_texts),
        )

    # -- HTTP ---------------------------------------------------------
    def _request(self, messages: list[dict[str, str]]) -> dict[str, Any]:
        body = {
            "model": self.model_id,
            "messages": messages,
            "max_tokens": self._max_tokens,
            "response_format": {"type": "json_object"},
        }
        if self.thinking == "enabled":
            # 注意：思考模式下 temperature 会被忽略（官方文档明示），
            # 因此「temperature=0 就是确定性的」这个说法在这里不成立。
            body["thinking"] = {"type": "enabled"}
            body["reasoning_effort"] = self.reasoning_effort
        else:
            body["thinking"] = {"type": "disabled"}
            body["temperature"] = self._temperature
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        try:
            with httpx.Client(
                timeout=self._timeout, transport=self._transport
            ) as client:
                response = client.post(
                    f"{self._base_url}/chat/completions", headers=headers, json=body
                )
        except httpx.HTTPError as exc:
            raise ModelCallError(f"网络错误: {type(exc).__name__}: {exc}") from exc

        if response.status_code != 200:
            raise ModelCallError(
                f"HTTP {response.status_code}: {response.text[:300]}"
            )
        return response.json()


def build_adapter(settings: dict, env: dict, *, transport: httpx.BaseTransport | None = None) -> DeepSeekAdapter:
    """从配置构造适配器。模型名只在这里读取一次，业务代码不感知。"""
    llm = settings.get("llm", {})
    provider = llm.get("default_provider")
    if provider != "deepseek":
        raise ValueError(f"当前只实现了 deepseek 适配器，配置为 {provider!r}")
    tier = llm.get("tier", "flash")
    model_id = env.get("DEEPSEEK_MODEL_PRO" if tier == "pro" else "DEEPSEEK_MODEL_FLASH")
    if not model_id:
        raise ValueError(f"config/.env 缺少模型 id（tier={tier}）")
    return DeepSeekAdapter(
        api_key=env.get("DEEPSEEK_API_KEY", ""),
        model_id=model_id,
        base_url=llm.get("base_url", DEFAULT_BASE_URL),
        timeout=float(llm.get("timeout_seconds", 300)),
        max_tokens=int(llm.get("max_tokens", 8000)),
        max_repairs=int(llm.get("max_retries", 2)),
        pricing=llm.get("pricing", {}),
        cache_dir=Path(llm["cache_dir"]) if llm.get("cache_enabled") else None,
        thinking=str(llm.get("thinking", "enabled")),
        reasoning_effort=str(llm.get("reasoning_effort", "low")),
    )
