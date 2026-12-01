"""有礼貌的 HTTP 客户端：限速、重试、遇到访问限制立即停止。

ADR-001 抓取边界（用户明确定义，不得放宽）：
  - 单个域名每秒最多 1 次请求
  - 不并发抓取
  - 失败最多重试 3 次，指数退避
  - 遇到 429 / 403 / 验证码 / 明确访问限制 → 立即停止该来源，不做任何规避
  - 不更换 IP、不使用代理池、不绕过任何限制

这个类的存在意义是让「守规矩」成为默认行为，而不是靠每次写脚本时记得。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

import httpx

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)

#: 出现这些信号即视为该来源不可继续自动抓取
_BLOCK_STATUS = frozenset({401, 403, 429, 503})
_CAPTCHA_MARKERS = ("验证码", "captcha", "人机验证", "访问过于频繁", "请稍后再试")


class AccessBlocked(RuntimeError):
    """来源明确限制访问。调用方必须停止该来源，不得重试或规避。"""


@dataclass
class RequestLog:
    url: str
    method: str
    status: int | None
    seconds: float
    attempts: int
    ok: bool
    note: str = ""


@dataclass
class PoliteClient:
    min_interval: float = 1.0
    max_retries: int = 3
    timeout: float = 30.0
    log: list[RequestLog] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._last_hit: dict[str, float] = {}
        self._client = httpx.Client(
            headers={"User-Agent": USER_AGENT, "Accept-Language": "zh-CN,zh;q=0.9"},
            timeout=self.timeout,
            follow_redirects=True,
        )

    # -- 生命周期 ---------------------------------------------------------
    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "PoliteClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- 限速 -------------------------------------------------------------
    def _throttle(self, host: str) -> None:
        now = time.monotonic()
        last = self._last_hit.get(host)
        if last is not None:
            wait = self.min_interval - (now - last)
            if wait > 0:
                time.sleep(wait)
        self._last_hit[host] = time.monotonic()

    # -- 请求 -------------------------------------------------------------
    def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        host = urlparse(url).netloc
        attempts = 0
        last_error: Exception | None = None

        for attempt in range(1, self.max_retries + 1):
            attempts = attempt
            self._throttle(host)
            started = time.monotonic()
            try:
                response = self._client.request(method, url, **kwargs)
            except Exception as exc:  # 网络层错误可以重试
                last_error = exc
                self.log.append(
                    RequestLog(url, method, None, time.monotonic() - started, attempt, False, type(exc).__name__)
                )
                self._backoff(attempt)
                continue

            elapsed = time.monotonic() - started
            body_head = ""
            try:
                body_head = response.text[:2000]
            except Exception:
                pass

            if response.status_code in _BLOCK_STATUS or any(m in body_head for m in _CAPTCHA_MARKERS):
                self.log.append(
                    RequestLog(url, method, response.status_code, elapsed, attempt, False,
                               "访问限制，已停止该来源")
                )
                raise AccessBlocked(
                    f"{host} 返回 {response.status_code} 或触发访问限制，按边界立即停止，不做规避"
                )

            if response.status_code >= 500 or response.status_code == 408:
                last_error = RuntimeError(f"HTTP {response.status_code}")
                self.log.append(
                    RequestLog(url, method, response.status_code, elapsed, attempt, False, "服务器错误，重试")
                )
                self._backoff(attempt)
                continue

            self.log.append(RequestLog(url, method, response.status_code, elapsed, attempt, True))
            return response

        self.log.append(RequestLog(url, method, None, 0.0, attempts, False, f"放弃: {last_error}"))
        raise RuntimeError(f"{method} {url} 重试 {attempts} 次后仍失败: {last_error}")

    def get(self, url: str, **kwargs: Any) -> httpx.Response:
        return self.request("GET", url, **kwargs)

    def post(self, url: str, **kwargs: Any) -> httpx.Response:
        return self.request("POST", url, **kwargs)

    @staticmethod
    def _backoff(attempt: int) -> None:
        time.sleep(min(2 ** (attempt - 1), 8))
