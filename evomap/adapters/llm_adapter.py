"""LLM 适配器 — 直接调用 OpenAI 兼容 API。

支持任何兼容 OpenAI Chat Completions 接口的服务：
    - OpenAI (https://api.openai.com/v1)
    - DeepSeek (https://api.deepseek.com/v1)
    - 通义千问 (https://dashscope.aliyuncs.com/compatible-mode/v1)
    - 本地 Ollama (http://localhost:11434/v1)
    - 其他兼容服务

配置项（config/.env）:
    LLM_API_KEY: API 密钥
    LLM_BASE_URL: API 基础 URL（含 /v1）
    LLM_MODEL: 模型名称（如 gpt-4o-mini、deepseek-chat）
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any, AsyncIterator

import httpx

logger = logging.getLogger(__name__)


class LLMError(Exception):
    """LLM 调用异常。"""


class LLMAdapter:
    """OpenAI 兼容 API 适配器。

    通过 HTTP 直接调用 /v1/chat/completions 接口，
    支持多轮对话（维护线程级消息历史）。

    使用示例::

        llm = LLMAdapter(
            api_key="sk-xxx",
            base_url="https://api.deepseek.com/v1",
            model="deepseek-chat",
        )
        reply = await llm.chat("你好", thread_id="session_1")
    """

    def __init__(
        self,
        api_key: str,
        base_url: str = "https://api.openai.com/v1",
        model: str = "gpt-4o-mini",
        timeout: float = 60.0,
    ):
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._model = model
        self._timeout = timeout
        self._client: httpx.AsyncClient | None = None
        # 线程级对话历史: {thread_id: [{"role": "...", "content": "..."}, ...]}
        self._histories: dict[str, list[dict[str, str]]] = {}
        # 系统提示词（可选）
        self._system_prompt: str | None = None

    def set_system_prompt(self, prompt: str) -> None:
        """设置系统提示词，会在每次对话前注入。"""
        self._system_prompt = prompt

    def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self._base_url,
                headers={"Authorization": f"Bearer {self._api_key}"},
                timeout=httpx.Timeout(self._timeout),
            )
        return self._client

    async def chat(
        self,
        message: str,
        thread_id: str = "default",
        temperature: float = 0.7,
        max_tokens: int | None = None,
    ) -> str:
        """发送消息并获取回复（维护多轮对话历史）。

        Args:
            message: 用户消息文本。
            thread_id: 会话线程 ID，相同 ID 共享对话历史。
            temperature: 采样温度。
            max_tokens: 最大生成 token 数。

        Returns:
            LLM 回复文本。

        Raises:
            LLMError: API 调用失败时抛出。
        """
        if not self._api_key:
            raise LLMError("LLM_API_KEY 未配置")

        # 构建消息列表
        history = self._histories.setdefault(thread_id, [])
        messages: list[dict[str, str]] = []

        if self._system_prompt:
            messages.append({"role": "system", "content": self._system_prompt})

        messages.extend(history)
        messages.append({"role": "user", "content": message})

        # 调用 API
        data = await self._call_api(messages, temperature, max_tokens)
        reply = (data["choices"][0]["message"].get("content") or "").strip()

        # 更新历史
        history.append({"role": "user", "content": message})
        history.append({"role": "assistant", "content": reply})

        # 限制历史长度（保留最近 20 轮）
        if len(history) > 40:
            self._histories[thread_id] = history[-40:]

        return reply

    async def chat_single(
        self,
        message: str,
        system_prompt: str | None = None,
        temperature: float = 0.7,
        max_tokens: int | None = None,
    ) -> str:
        """单轮对话（不维护历史，适合候选生成等无状态调用）。

        Args:
            message: 用户消息文本。
            system_prompt: 可选系统提示词。
            temperature: 采样温度。
            max_tokens: 最大生成 token 数。

        Returns:
            LLM 回复文本。
        """
        if not self._api_key:
            raise LLMError("LLM_API_KEY 未配置")

        messages: list[dict[str, str]] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": message})

        data = await self._call_api(messages, temperature, max_tokens)
        return (data["choices"][0]["message"].get("content") or "").strip()

    async def chat_single_stream(
        self,
        message: str,
        system_prompt: str | None = None,
        temperature: float = 0.7,
        max_tokens: int | None = None,
    ) -> AsyncIterator[str]:
        """单轮流式对话 — 逐块 yield 文本内容。

        适用于候选生成等无状态调用，使用 SSE (Server-Sent Events) 流式
        返回，调用方可逐步接收并处理内容（如动态追加到候选栏）。

        Args:
            message: 用户消息文本。
            system_prompt: 可选系统提示词。
            temperature: 采样温度。
            max_tokens: 最大生成 token 数。

        Yields:
            str: 增量文本片段（delta content）。

        Raises:
            LLMError: API 调用失败时抛出。
        """
        if not self._api_key:
            raise LLMError("LLM_API_KEY 未配置")

        messages: list[dict[str, str]] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": message})

        async for chunk in self._call_api_stream(messages, temperature, max_tokens):
            yield chunk

    async def _call_api(
        self,
        messages: list[dict[str, str]],
        temperature: float = 0.7,
        max_tokens: int | None = None,
        tools: list[dict] | None = None,
        tool_choice: str | None = None,
    ) -> dict[str, Any]:
        """调用 Chat Completions API。

        Args:
            tools: OpenAI function calling 格式的工具定义列表。
            tool_choice: 工具选择策略 ("auto" / "none" / {"type": "function", ...})。

        Returns:
            完整的 API 响应 dict（含 choices[0].message）。
            当 LLM 决定调用工具时，message 中会包含 tool_calls 字段。
        """
        client = self._ensure_client()

        payload: dict[str, Any] = {
            "model": self._model,
            "messages": messages,
            "temperature": temperature,
        }
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = tool_choice or "auto"

        try:
            resp = await client.post(
                "/chat/completions", json=payload, timeout=self._timeout
            )

            if resp.status_code != 200:
                error_text = resp.text[:500]
                raise LLMError(
                    f"API 返回 {resp.status_code}: {error_text}"
                )

            data = resp.json()
            logger.debug(
                "LLM 回复: model=%s tokens=%s",
                self._model,
                data.get("usage", {}).get("total_tokens", "?"),
            )
            return data

        except httpx.HTTPError as e:
            raise LLMError(f"HTTP 请求失败: {e}") from e
        except (KeyError, IndexError) as e:
            raise LLMError(f"解析 API 响应失败: {e}") from e

    async def _call_api_stream(
        self,
        messages: list[dict[str, str]],
        temperature: float = 0.7,
        max_tokens: int | None = None,
    ) -> AsyncIterator[str]:
        """流式调用 Chat Completions API，逐块 yield delta content。

        解析 SSE 格式响应：每行以 "data: " 前缀，内容为 JSON，
        其中 choices[0].delta.content 为增量文本。
        流结束标志为 "data: [DONE]"。
        """
        client = self._ensure_client()

        payload: dict[str, Any] = {
            "model": self._model,
            "messages": messages,
            "temperature": temperature,
            "stream": True,
        }
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens

        try:
            async with client.stream(
                "POST", "/chat/completions", json=payload, timeout=self._timeout
            ) as resp:
                if resp.status_code != 200:
                    error_text = await resp.aread()
                    raise LLMError(
                        f"API 返回 {resp.status_code}: "
                        f"{error_text.decode('utf-8', errors='replace')[:500]}"
                    )

                async for line in resp.aiter_lines():
                    if not line:
                        continue
                    # SSE 行以 "data: " 开头
                    if not line.startswith("data:"):
                        continue
                    data_str = line[len("data:"):].strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data_str)
                        delta = chunk["choices"][0].get("delta", {})
                        content = delta.get("content")
                        if content:
                            yield content
                    except (json.JSONDecodeError, KeyError, IndexError) as e:
                        logger.debug("跳过无法解析的 SSE 行: %s (%s)", data_str, e)
                        continue

        except httpx.HTTPError as e:
            raise LLMError(f"HTTP 流式请求失败: {e}") from e

    async def chat_with_tools(
        self,
        message: str,
        tools: list[dict],
        tool_executor: Any,
        system_prompt: str | None = None,
        temperature: float = 0.7,
        max_tokens: int | None = None,
        max_tool_rounds: int = 3,
    ) -> dict[str, Any]:
        """带工具调用的单轮对话（自动执行 tool calling 循环）。

        当 LLM 决定调用工具时，自动执行工具并将结果发回 LLM，
        直到 LLM 返回纯文本回复或达到最大轮次。

        Args:
            message: 用户消息。
            tools: OpenAI function calling 格式的工具定义列表。
            tool_executor: 可调用对象，接收 (tool_name, arguments_dict)，
                           返回工具执行结果字符串。
            system_prompt: 可选系统提示词。
            temperature: 采样温度。
            max_tokens: 最大生成 token 数。
            max_tool_rounds: 最大工具调用轮次（防止无限循环）。

        Returns:
            {"content": str, "tool_failures": int, "tools_total": int}
            tool_failures 为执行失败/未配置的工具调用次数。
        """
        if not self._api_key:
            raise LLMError("LLM_API_KEY 未配置")

        messages: list[dict[str, Any]] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": message})

        tool_failures = 0
        tools_total = 0

        # 标记工具结果为失败的关键词
        _FAILURE_MARKERS = ("暂未配置", "暂不可用", "工具执行失败", "未配置")

        for round_idx in range(max_tool_rounds + 1):
            data = await self._call_api(
                messages, temperature, max_tokens, tools=tools
            )
            msg = data["choices"][0]["message"]
            tool_calls = msg.get("tool_calls")

            if not tool_calls:
                # LLM 返回纯文本回复
                content = (msg.get("content") or "").strip()
                return {
                    "content": content,
                    "tool_failures": tool_failures,
                    "tools_total": tools_total,
                }

            if round_idx >= max_tool_rounds:
                # 达到最大轮次，返回最后的 content 或提示
                content = (msg.get("content") or "工具调用轮次已达上限。").strip()
                return {
                    "content": content,
                    "tool_failures": tool_failures,
                    "tools_total": tools_total,
                }

            # 将 assistant 的 tool_calls 消息加入历史
            messages.append(msg)

            # 执行每个工具调用，将结果作为 tool 角色消息发回
            for tc in tool_calls:
                fn = tc.get("function", {})
                name = fn.get("name", "")
                args_str = fn.get("arguments", "{}")
                tc_id = tc.get("id", "")
                try:
                    args = json.loads(args_str) if args_str else {}
                except json.JSONDecodeError:
                    args = {}

                tools_total += 1
                try:
                    result = tool_executor(name, args)
                    logger.info("工具调用: %s(%s) → %s", name, args, result[:100])
                    # 检测工具结果是否表示失败/未配置
                    if any(m in result for m in _FAILURE_MARKERS):
                        tool_failures += 1
                except Exception as e:
                    result = f"工具执行失败: {e}"
                    tool_failures += 1
                    logger.warning("工具执行失败: %s(%s) → %s", name, args, e)

                messages.append({
                    "role": "tool",
                    "tool_call_id": tc_id,
                    "content": str(result),
                })

        return {
            "content": "工具调用循环异常结束。",
            "tool_failures": tool_failures,
            "tools_total": tools_total,
        }

    async def health_check(self) -> bool:
        """检查 API 是否可用（发送一个简单请求）。"""
        if not self._api_key:
            return False
        try:
            await self.chat_single("ping", temperature=0.0, max_tokens=5)
            return True
        except Exception as e:
            logger.debug("LLM 健康检查失败: %s", e)
            return False

    def clear_history(self, thread_id: str | None = None) -> None:
        """清除对话历史。

        Args:
            thread_id: 指定线程 ID，None 则清除所有。
        """
        if thread_id is None:
            self._histories.clear()
        else:
            self._histories.pop(thread_id, None)

    async def close(self) -> None:
        """关闭 HTTP 客户端。"""
        if self._client is not None:
            await self._client.aclose()
            self._client = None
