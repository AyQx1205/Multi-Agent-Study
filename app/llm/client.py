from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any, Protocol

try:  # httpx 只在真实模型模式下需要；缺了也不影响 Mock 与测试
    import httpx
except Exception:  # pragma: no cover
    httpx = None  # type: ignore[assignment]

from app.metrics import metrics

logger = logging.getLogger(__name__)

BANNED_PATTERNS = [
    r"答案是",
    r"答案为",
    r"所以\s*x\s*=",
    r"顶点(坐标)?是",
    r"最终结果",
    r"x\s*=\s*-?\d",
]
MAX_REPLY_CHARS = 200


class LLMClient(Protocol):
    async def complete(
        self, system: str, user: str, *, max_tokens: int = 300, temperature: float = 0.4
    ) -> str: ...


class ToolCallingUnsupported(RuntimeError):
    """模型/网关不支持 tools 参数；调用方应退回普通补全。"""


class MockLLM:
    """确定性假模型：零成本、可注入延迟与失败，单测默认用它。

    `scripted_tool_calls` 用于测试工具循环：按顺序吐出 tool_calls，最后给文本。
    """

    def __init__(
        self,
        delay: float = 0.0,
        fail_times: int = 0,
        scripted_tool_calls: list[list[dict[str, Any]]] | None = None,
        final_text: str = "先别急着算。你觉得题目里哪个条件最关键？",
    ) -> None:
        self.delay = delay
        self.fail_times = fail_times
        self.calls: list[tuple[str, str]] = []
        self.tool_calls: list[tuple[str, str, list[dict[str, Any]]]] = []
        self._scripted = list(scripted_tool_calls or [])
        self.final_text = final_text

    async def complete(
        self, system: str, user: str, *, max_tokens: int = 300, temperature: float = 0.4
    ) -> str:
        self.calls.append((system, user))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail_times > 0:
            self.fail_times -= 1
            metrics.inc("llm_calls_total", result="error", model="mock")
            raise RuntimeError("mock llm failure")
        metrics.inc("llm_calls_total", result="ok", model="mock")
        return self.final_text

    async def complete_with_tools(
        self,
        system: str,
        user: str,
        *,
        tools: list[dict[str, Any]],
        execute: Any,
        max_rounds: int = 3,
        max_tokens: int = 600,
        temperature: float = 0.3,
    ) -> tuple[str, list[dict[str, Any]]]:
        """按脚本先请求工具、再给最终文本（模拟 function calling 两轮）。"""
        self.calls.append((system, user))
        self.tool_calls.append((system, user, tools))
        trace: list[dict[str, Any]] = []
        rounds = 0
        while self._scripted and rounds < max_rounds:
            calls = self._scripted.pop(0)
            results = []
            for call in calls:
                function = call.get("function", {})
                name = function.get("name", "")
                raw_args = function.get("arguments") or "{}"
                try:
                    args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                except json.JSONDecodeError:
                    args = {}
                result = await execute(name, args)
                trace.append({"name": name, "arguments": args, "result": result})
                results.append({"tool_call_id": call.get("id", name), "result": result})
            rounds += 1
            if not results:
                break
        metrics.inc("llm_calls_total", result="ok", model="mock")
        return self.final_text, trace


class OpenAICompatibleLLM:
    """兼容 /chat/completions 的服务（OpenAI、DeepSeek、百炼、本地 vLLM 等）。"""

    RETRYABLE_STATUS = {429, 500, 502, 503, 504}

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        timeout: float = 8.0,
        max_retries: int = 2,
        retry_backoff: float = 0.5,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout = timeout
        self.max_retries = max(0, max_retries)
        self.retry_backoff = max(0.0, retry_backoff)
        self._client = client
        self._owns_client = client is None

    async def _get_client(self) -> Any:
        if httpx is None:
            raise RuntimeError("httpx is required for OpenAICompatibleLLM")
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.timeout)
        return self._client

    async def aclose(self) -> None:
        """lifespan 关闭时释放连接池；外部注入的 client 由调用方负责。"""
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    async def complete(
        self, system: str, user: str, *, max_tokens: int = 300, temperature: float = 0.4
    ) -> str:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        data = await self._post_chat(payload)
        return _message_text(data)

    async def complete_with_tools(
        self,
        system: str,
        user: str,
        *,
        tools: list[dict[str, Any]],
        execute: Any,
        max_rounds: int = 3,
        max_tokens: int = 600,
        temperature: float = 0.3,
    ) -> tuple[str, list[dict[str, Any]]]:
        """带 function calling 的补全。

        `execute(name, args) -> str` 由调用方提供。返回 (最终文本, 调用轨迹)。
        网关不支持 tools 时抛 `ToolCallingUnsupported`，调用方退回普通补全。
        """
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
        trace: list[dict[str, Any]] = []

        for round_index in range(max(1, max_rounds)):
            payload: dict[str, Any] = {
                "model": self.model,
                "messages": messages,
                "tools": tools,
                "tool_choice": "auto",
                "max_tokens": max_tokens,
                "temperature": temperature,
            }
            try:
                data = await self._post_chat(payload)
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
                # 400/404/422：网关或模型不认 tools（不同厂商报错码不一样）
                if status in {400, 404, 422}:
                    raise ToolCallingUnsupported(
                        f"tools not supported by gateway (HTTP {status})"
                    ) from exc
                raise

            message = ((data.get("choices") or [{}])[0] or {}).get("message") or {}
            tool_calls = message.get("tool_calls") or []
            if not tool_calls:
                return _message_text(data), trace

            messages.append(
                {
                    "role": "assistant",
                    "content": message.get("content"),
                    "tool_calls": tool_calls,
                }
            )
            for call in tool_calls:
                function = call.get("function") or {}
                name = function.get("name", "")
                raw_args = function.get("arguments") or "{}"
                try:
                    args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                except json.JSONDecodeError:
                    args = {}
                result = await execute(name, args)
                trace.append({"name": name, "arguments": args, "result": result})
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.get("id", name),
                        "content": str(result),
                    }
                )
            logger.info(
                "llm tool round=%s calls=%s", round_index + 1, [c["name"] for c in trace]
            )

        # 轮数用尽：再来一次不带 tools 的普通补全，避免把半成品当答案
        logger.warning("tool rounds exhausted (%s), falling back to plain completion", max_rounds)
        messages.append({"role": "user", "content": "请只用一句话引导学生，不要给答案。"})
        data = await self._post_chat(
            {
                "model": self.model,
                "messages": messages,
                "max_tokens": max_tokens,
                "temperature": temperature,
            }
        )
        return _message_text(data), trace

    async def _post_chat(self, payload: dict[str, Any]) -> dict[str, Any]:
        """发一次 /chat/completions，带超时重试与可重试状态码。"""
        client = await self._get_client()
        headers = {"Authorization": f"Bearer {self.api_key}"}
        url = f"{self.base_url}/chat/completions"

        last_error: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                response = await client.post(url, json=payload, headers=headers)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = exc
                if attempt >= self.max_retries:
                    break
                await asyncio.sleep(self.retry_backoff * (2 ** attempt))
                continue

            if response.status_code in self.RETRYABLE_STATUS and attempt < self.max_retries:
                logger.warning(
                    "llm retryable status=%s attempt=%s", response.status_code, attempt + 1
                )
                await asyncio.sleep(self.retry_backoff * (2 ** attempt))
                continue

            try:
                response.raise_for_status()
            except httpx.HTTPStatusError:
                logger.warning(
                    "llm http error status=%s body=%s",
                    response.status_code,
                    response.text[:200],
                )
                raise

            data = response.json()
            usage = data.get("usage") or {}
            logger.info(
                "llm ok model=%s prompt_tokens=%s completion_tokens=%s",
                self.model,
                usage.get("prompt_tokens"),
                usage.get("completion_tokens"),
            )
            metrics.inc("llm_calls_total", result="ok", model=self.model)
            return data

        metrics.inc("llm_calls_total", result="error", model=self.model)
        raise RuntimeError(
            f"llm request failed after {self.max_retries + 1} attempts"
        ) from last_error


def _message_text(data: dict[str, Any]) -> str:
    """从补全响应里取出文本（兼容多段 content 的网关）。"""
    choice = (data.get("choices") or [{}])[0] or {}
    message = choice.get("message") or {}
    content = message.get("content")
    if isinstance(content, list):
        content = "".join(
            str(part.get("text", "")) if isinstance(part, dict) else str(part)
            for part in content
        )
    return (content or "").strip()


def guard_response(text: str, max_chars: int = MAX_REPLY_CHARS) -> tuple[bool, str]:
    """出口护栏：长度、泄题、多问。返回 (是否通过, 原因)。"""
    text = (text or "").strip()
    if not text:
        return False, "empty"
    if len(text) > max_chars:
        return False, "too_long"
    for pattern in BANNED_PATTERNS:
        if re.search(pattern, text):
            return False, f"leak:{pattern}"
    if text.count("？") + text.count("?") > 1:
        return False, "multi_question"
    return True, "ok"
