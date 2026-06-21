"""上下文管道 — 从文件记忆系统加载用户上下文，增强用户消息。

数据流: 用户消息 → FileMemory 检索 (L0近期+L1关键词+L2归档) → 上下文增强

依赖: file_memory.FileMemory
"""
from __future__ import annotations

import logging

from ..adapters.file_memory import FileMemory

logger = logging.getLogger(__name__)

# 上下文前缀模板
_CONTEXT_PREFIX = """[历史对话上下文]
以下是该用户与助手的近期对话历史和相关信息。请结合这些背景进行回复：

{context}

---
[当前消息]
{message}"""


async def enrich_message_with_context(
    memory: FileMemory,
    session_id: str,
    user_message: str,
    token_budget: int = 32000,
    include_long_term: bool = True,
) -> str:
    """从文件记忆系统加载上下文并增强用户消息。

    三层上下文检索:
        1. L0 — 近期对话历史 (get_context)
        2. L1 — 关键词搜索相关记忆 (search_memory)
        3. L2 — 归档中的长期记忆 (get_long_term_context)

    Args:
        memory: 文件记忆系统实例。
        session_id: 会话 ID。
        user_message: 原始用户消息。
        token_budget: 上下文 Token 预算。
        include_long_term: 是否包含长期记忆搜索。

    Returns:
        增强后的消息文本，包含上下文前缀。如果无上下文则返回原消息。
    """
    ctx_parts: list[str] = []

    # L0: 近期对话历史
    try:
        history = await memory.get_context(session_id, token_budget=token_budget)
        if history and history.strip():
            ctx_parts.append(history)
    except Exception as e:
        logger.debug("获取会话历史失败: %s", e)

    # L1: 关键词搜索
    try:
        memories = await memory.search_memory(session_id, user_message, limit=3)
        if memories:
            ctx_parts.append("[相关历史记忆]\n" + "\n".join(f"- {m}" for m in memories))
    except Exception as e:
        logger.debug("搜索记忆失败: %s", e)

    # L2: 长期记忆（归档）
    if include_long_term:
        try:
            long_term = await memory.get_long_term_context(session_id, user_message)
            if long_term and long_term.strip():
                ctx_parts.append("[用户偏好与长期信息]\n" + long_term)
        except Exception as e:
            logger.debug("获取长期记忆失败: %s", e)

    # 组合上下文
    if ctx_parts:
        combined = "\n\n".join(ctx_parts)
        enriched = _CONTEXT_PREFIX.format(context=combined, message=user_message)
        logger.debug("消息已增强: session=%s context_parts=%d", session_id, len(ctx_parts))
        return enriched

    return user_message


def build_context_only(
    context_parts: list[str],
    user_message: str,
) -> str:
    """从已获取的上下文字段构建增强消息。

    Args:
        context_parts: 上下文文本片段列表。
        user_message: 原始用户消息。

    Returns:
        包含上下文前缀的增强消息，或原消息（如果 context_parts 为空）。
    """
    if not context_parts:
        return user_message
    combined = "\n\n".join(context_parts)
    return _CONTEXT_PREFIX.format(context=combined, message=user_message)
