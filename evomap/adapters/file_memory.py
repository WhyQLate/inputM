"""文件记忆系统 — 基于 JSON 文件的轻量级对话记忆。

提供与 OpenVikingAdapter 兼容的接口，使用 JSON 文件持久化存储：
    - data/memory/sessions/{session_id}.json — 当前会话对话历史
    - data/memory/archives/{session_id}_{timestamp}.json — 归档的会话

支持:
    - 对话历史存储与检索
    - 简单关键词匹配搜索
    - 会话归档（保留最近 N 条，旧消息移至归档文件）
"""
from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# session_id 白名单：仅允许字母、数字、下划线、短横线，防路径遍历与 glob 注入
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _sanitize_session_id(session_id: str) -> str:
    """清洗 session_id，防止路径遍历与 glob 元字符注入。

    仅允许字母/数字/下划线/短横线；非法输入用下划线替换危险字符。
    空值返回 "default"。
    """
    if not session_id:
        return "default"
    if _SESSION_ID_RE.match(session_id):
        return session_id
    # 对非法字符做转义，保留可见性
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "_", session_id)
    return cleaned or "default"


class FileMemory:
    """JSON 文件记忆系统。

    使用示例::

        mem = FileMemory(storage_path="./data/memory")
        await mem.initialize()
        await mem.save_conversation("s1", "你好", "你好呀")
        history = await mem.get_context("s1")
    """

    def __init__(self, storage_path: str | Path = "./data/memory"):
        self._storage = Path(storage_path)
        self._sessions_dir = self._storage / "sessions"
        self._archives_dir = self._storage / "archives"
        self._initialized = False

    async def initialize(self) -> None:
        """初始化存储目录。"""
        self._sessions_dir.mkdir(parents=True, exist_ok=True)
        self._archives_dir.mkdir(parents=True, exist_ok=True)
        self._initialized = True
        logger.info("文件记忆系统已初始化: %s", self._storage)

    def _session_file(self, session_id: str) -> Path:
        safe_id = _sanitize_session_id(session_id)
        return self._sessions_dir / f"{safe_id}.json"

    def _load_session(self, session_id: str) -> list[dict[str, Any]]:
        """加载会话历史。"""
        f = self._session_file(session_id)
        if not f.exists():
            return []
        try:
            return json.loads(f.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as e:
            logger.warning("加载会话失败: %s error=%s", session_id, e)
            return []

    def _save_session(self, session_id: str, messages: list[dict[str, Any]]) -> None:
        """保存会话历史。"""
        f = self._session_file(session_id)
        f.write_text(
            json.dumps(messages, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    async def save_conversation(
        self,
        session_id: str,
        user_msg: str,
        assistant_reply: str,
    ) -> None:
        """保存一轮对话。"""
        messages = self._load_session(session_id)
        messages.append({
            "role": "user",
            "content": user_msg,
            "timestamp": time.time(),
        })
        messages.append({
            "role": "assistant",
            "content": assistant_reply,
            "timestamp": time.time(),
        })
        self._save_session(session_id, messages)
        logger.debug("对话已保存: session=%s total=%d", session_id, len(messages))

    async def get_context(
        self,
        session_id: str,
        token_budget: int = 32000,
    ) -> str:
        """获取会话的近期对话历史。

        按 token 预算截取最近的对话，格式化为文本。
        """
        messages = self._load_session(session_id)
        if not messages:
            return ""

        # 粗略估算：1 个汉字 ≈ 2 token，1 个英文单词 ≈ 1.5 token
        # 从最近的消息开始，按预算截取
        selected: list[dict[str, Any]] = []
        approx_tokens = 0
        for msg in reversed(messages):
            content = msg.get("content", "")
            msg_tokens = len(content) * 2  # 粗略估算
            if approx_tokens + msg_tokens > token_budget:
                break
            selected.insert(0, msg)
            approx_tokens += msg_tokens

        if not selected:
            return ""

        lines: list[str] = []
        for msg in selected:
            role = msg.get("role", "unknown")
            content = msg.get("content", "")
            role_label = "用户" if role == "user" else "助手"
            lines.append(f"{role_label}: {content}")

        return "\n".join(lines)

    async def search_memory(
        self,
        session_id: str,
        query: str,
        limit: int = 3,
    ) -> list[str]:
        """简单关键词搜索：在会话历史中查找包含查询关键词的消息。

        Args:
            session_id: 会话 ID。
            query: 搜索查询文本。
            limit: 最大返回数。

        Returns:
            匹配的消息内容列表。
        """
        messages = self._load_session(session_id)
        if not messages or not query:
            return []

        # 简单关键词匹配
        keywords = [w for w in query.split() if len(w) > 1]
        if not keywords:
            keywords = [query]

        scored: list[tuple[float, str]] = []
        for msg in messages:
            content = msg.get("content", "")
            if not content:
                continue
            score = sum(1 for kw in keywords if kw in content)
            if score > 0:
                scored.append((score, content))

        scored.sort(key=lambda x: x[0], reverse=True)
        return [content for _, content in scored[:limit]]

    async def get_long_term_context(
        self,
        session_id: str,
        query: str,
    ) -> str:
        """获取长期上下文：搜索归档文件中的相关对话。

        Args:
            session_id: 会话 ID。
            query: 查询文本。

        Returns:
            匹配的长期记忆文本，无匹配时返回空字符串。
        """
        results: list[str] = []

        # 搜索归档文件
        if self._archives_dir.exists():
            keywords = [w for w in query.split() if len(w) > 1] or [query]
            safe_id = _sanitize_session_id(session_id)
            for archive in self._archives_dir.glob(f"{safe_id}_*.json"):
                try:
                    messages = json.loads(archive.read_text(encoding="utf-8"))
                    for msg in messages:
                        content = msg.get("content", "")
                        if any(kw in content for kw in keywords):
                            results.append(content)
                            if len(results) >= 3:
                                break
                except (json.JSONDecodeError, OSError):
                    continue
                if len(results) >= 3:
                    break

        return "\n".join(f"- {r}" for r in results) if results else ""

    async def archive_session(
        self,
        session_id: str,
        keep_recent_count: int = 10,
    ) -> None:
        """归档会话：保留最近 N 条消息，旧消息移至归档文件。"""
        messages = self._load_session(session_id)
        if len(messages) <= keep_recent_count:
            return

        # 分割
        to_archive = messages[:-keep_recent_count]
        to_keep = messages[-keep_recent_count:]

        # 写入归档
        timestamp = time.strftime("%Y%m%d_%H%M%S")
        archive_file = self._archives_dir / f"{session_id}_{timestamp}.json"
        archive_file.write_text(
            json.dumps(to_archive, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        # 更新会话文件
        self._save_session(session_id, to_keep)
        logger.info(
            "会话已归档: session=%s archived=%d kept=%d",
            session_id, len(to_archive), len(to_keep),
        )

    async def close(self) -> None:
        """清理资源（文件系统无需特殊清理）。"""
        pass
