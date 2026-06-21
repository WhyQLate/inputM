"""Agent 推理管道 — 将增强消息发送给 LLM 并获取回复。

数据流: 增强消息 → LLM Adapter (Chat Completions API) → 回复

依赖: llm_adapter.LLMAdapter
"""
from __future__ import annotations

import logging

from ..adapters.llm_adapter import LLMAdapter, LLMError

logger = logging.getLogger(__name__)


async def run_agent_inference(
    llm: LLMAdapter,
    thread_id: str,
    enriched_message: str,
    temperature: float = 0.7,
    timeout: float = 60.0,
) -> str:
    """将增强消息发送给 LLM 并获取回复。

    Args:
        llm: LLM 适配器实例。
        thread_id: 线程 ID（也作为会话 ID）。
        enriched_message: 已增强的用户消息（含上下文前缀）。
        temperature: 采样温度。
        timeout: 超时时间（秒）。

    Returns:
        LLM 回复文本。

    Raises:
        LLMError: 当 LLM 调用失败时。
    """
    logger.info("发送消息到 LLM: thread=%s", thread_id)

    try:
        reply = await llm.chat(
            message=enriched_message,
            thread_id=thread_id,
            temperature=temperature,
        )
        logger.info("收到 LLM 回复: thread=%s len=%d", thread_id, len(reply))
        return reply
    except LLMError as e:
        logger.error("LLM 推理失败: thread=%s error=%s", thread_id, e)
        raise


async def run_agent_inference_safe(
    llm: LLMAdapter,
    thread_id: str,
    enriched_message: str,
    temperature: float = 0.7,
    timeout: float = 60.0,
    fallback_reply: str = "抱歉，我暂时无法处理你的请求，请稍后再试。",
) -> str:
    """安全的 Agent 推理：失败时返回降级回复而非抛出异常。

    Args:
        llm: LLM 适配器实例。
        thread_id: 线程 ID。
        enriched_message: 增强消息。
        temperature: 采样温度。
        timeout: 超时时间。
        fallback_reply: 降级回复文本。

    Returns:
        LLM 回复或降级回复。
    """
    try:
        return await run_agent_inference(
            llm=llm,
            thread_id=thread_id,
            enriched_message=enriched_message,
            temperature=temperature,
            timeout=timeout,
        )
    except Exception as e:
        logger.exception("Agent 推理失败，返回降级回复: thread=%s error=%s", thread_id, e)
        return fallback_reply
