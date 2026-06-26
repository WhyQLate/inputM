"""记忆存储管道 — 将对话记录存入文件记忆系统，定期触发记忆归档。

数据流: 对话记录 → FileMemory 存储 → 达阈值自动归档

依赖: file_memory.FileMemory
"""
from __future__ import annotations

import logging
from collections import defaultdict

from ..adapters.file_memory import FileMemory

logger = logging.getLogger(__name__)

# 会话消息计数器（内存中，用于跟踪归档阈值）
_session_msg_counts: defaultdict[str, int] = defaultdict(int)


async def persist_conversation(
    memory: FileMemory,
    session_id: str,
    user_msg: str,
    assistant_reply: str,
    auto_archive_threshold: int = 50,
) -> None:
    """保存一轮对话到文件记忆系统，达阈值时自动触发归档。

    隐私模式（PRIVACY_MODE=true）下直接返回，不写入 memory，
    用于"临时对话"场景。

    Args:
        memory: 文件记忆系统实例。
        session_id: 会话 ID。
        user_msg: 用户消息文本。
        assistant_reply: LLM 回复文本。
        auto_archive_threshold: 消息数阈值，超出后自动归档。
    """
    # 隐私模式：不写入 memory
    try:
        from evomap.pipeline.signal_logger import is_privacy_mode
        if is_privacy_mode():
            logger.info("隐私模式启用，跳过对话持久化: session=%s", session_id)
            return
    except Exception:
        pass

    try:
        await memory.save_conversation(session_id, user_msg, assistant_reply)
    except Exception as e:
        logger.error("保存对话失败: session=%s error=%s", session_id, e)
        return

    # 更新计数器
    _session_msg_counts[session_id] += 2  # user + assistant 各计1条

    # 检查是否达到归档阈值
    current = _session_msg_counts[session_id]
    if current >= auto_archive_threshold:
        try:
            await memory.archive_session(session_id, keep_recent_count=10)
            logger.info(
                "会话已归档: session=%s messages=%d", session_id, current
            )
            _session_msg_counts[session_id] = 10  # 重置为保留的消息数
        except Exception as e:
            logger.warning("归档会话失败: session=%s error=%s", session_id, e)


def reset_counter(session_id: str) -> None:
    """重置指定会话的消息计数器（用于会话重置）。"""
    _session_msg_counts.pop(session_id, None)


def get_counter(session_id: str) -> int:
    """获取指定会话的当前消息计数。"""
    return _session_msg_counts.get(session_id, 0)
