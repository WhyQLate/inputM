"""统一共享层 — OpenHuman 与 inputmethod 的上下文/记忆/进化双向同步。

架构：
    shared_state.json（中心存储）
        ├── context: 最近对话摘要（双向同步）
        ├── memory: 用户偏好/人格设定/关键事实（双向同步）
        └── evolution: 进化产物（EvolutionConsumer 写入，两边读取）
            ├── persona_overrides: 人格补正 prompt 覆盖
            ├── route_keywords: 路由关键词
            ├── behavior_tuning: 行为调优参数
            └── skills: 技能列表

同步方向：
    inputmethod → OpenHuman：
        - shared_state.json → memory_kv_set（用户偏好/人格设定）
        - shared_state.json → agent_registry_update（进化 prompt）
    OpenHuman → inputmethod：
        - memory_tree_recall → 上下文增强（关键记忆）
        - threads_messages_list → FileMemory（对话历史）

进化闭环：
    Evolver 产生 Gene → EvolutionConsumer
        → 写入 shared_state.json（inputmethod 读取）
        → RPC 应用到 OpenHuman（OpenHuman 读取）
    两边行为同步改变 → 用户反馈 → 信号记录 → Evolver（闭环）
"""
from __future__ import annotations

import copy
import json
import logging
import time
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..adapters.openhuman_adapter import OpenHumanAdapter

logger = logging.getLogger(__name__)

# 中心存储文件
_SHARED_STATE_FILE = Path("data/memory/shared_state.json")

# 默认共享状态
_DEFAULT_STATE = {
    "version": 1,
    "updated_at": "",
    "context": {
        "recent_summary": "",  # 最近对话摘要
        "session_count": 0,
    },
    "memory": {
        "user_preferences": [],  # 用户偏好列表
        "persona_settings": {},  # 人格设定
        "key_facts": [],  # 关键事实
    },
    "evolution": {
        "persona_overrides": [],  # 人格补正 prompt 覆盖
        "route_keywords": {
            "openhuman_keywords": [],
            "llm_keywords": [],
        },
        "behavior_tuning": {},  # 行为调优参数
        "skills": [],  # 技能列表
    },
}


class SharedBridge:
    """OpenHuman 与 inputmethod 的统一共享层。

    用法::

        bridge = SharedBridge(oh_adapter)
        bridge.load()                    # 加载共享状态
        bridge.sync_to_openhuman()       # 将共享状态同步到 OpenHuman
        bridge.sync_from_openhuman()     # 从 OpenHuman 读取记忆
        bridge.save()                    # 保存共享状态
    """

    def __init__(self, oh: "OpenHumanAdapter | None" = None):
        self.oh = oh
        self._state: dict = {}
        self.load()

    # ========== 状态管理 ==========

    def load(self) -> dict:
        """加载共享状态。"""
        try:
            if _SHARED_STATE_FILE.exists():
                self._state = json.loads(
                    _SHARED_STATE_FILE.read_text(encoding="utf-8")
                )
                # 确保所有字段存在
                for key, default in _DEFAULT_STATE.items():
                    if key not in self._state:
                        self._state[key] = (
                            default.copy() if isinstance(default, dict) else default
                        )
            else:
                self._state = copy.deepcopy(_DEFAULT_STATE)
        except Exception as e:
            logger.warning("加载共享状态失败，使用默认值: %s", e)
            self._state = copy.deepcopy(_DEFAULT_STATE)
        return self._state

    def save(self) -> None:
        """保存共享状态。"""
        try:
            self._state["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            _SHARED_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            _SHARED_STATE_FILE.write_text(
                json.dumps(self._state, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception as e:
            logger.warning("保存共享状态失败: %s", e)

    @property
    def state(self) -> dict:
        return self._state

    # ========== 进化产物写入（EvolutionConsumer 调用） ==========

    def apply_persona_override(
        self, prompt: str, gene_id: str = "", persona_id: str = "cat"
    ) -> None:
        """应用人格补正 prompt 覆盖（inputmethod 候选生成器读取）。

        Args:
            prompt: 进化 prompt 内容。
            gene_id: Gene ID。
            persona_id: 人格 ID，不同人格的进化产物隔离存储。
        """
        overrides = self._state["evolution"]["persona_overrides"]
        # 避免重复（同人格下相同 prompt 不重复添加）
        for item in overrides:
            if (
                item.get("prompt") == prompt
                and item.get("persona_id", "cat") == persona_id
            ):
                return
        overrides.append({
            "prompt": prompt,
            "gene_id": gene_id,
            "persona_id": persona_id,
            "applied_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        })
        # 最多保留 20 条覆盖（每个人格最多 10 条）
        if len(overrides) > 20:
            # 优先保留最近的人格记录
            self._state["evolution"]["persona_overrides"] = overrides[-20:]
        self.save()
        logger.info(
            "人格补正覆盖已写入共享状态 (persona=%s): %s...",
            persona_id, prompt[:50]
        )

    def apply_behavior_tuning(self, key: str, value) -> None:
        """应用行为调优参数。"""
        self._state["evolution"]["behavior_tuning"][key] = value
        self.save()
        logger.info("行为调优已写入共享状态: %s=%s", key, value)

    def apply_skill(self, name: str, content: str) -> None:
        """应用技能建议。"""
        skills = self._state["evolution"]["skills"]
        # 去重
        for item in skills:
            if item.get("name") == name:
                item["content"] = content
                item["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
                self.save()
                return
        skills.append({
            "name": name,
            "content": content[:500],  # 只存摘要
            "applied_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        })
        self.save()
        logger.info("技能已写入共享状态: %s", name)

    def apply_route_keywords(
        self, openhuman_keywords: list[str], llm_keywords: list[str]
    ) -> None:
        """应用路由关键词。"""
        self._state["evolution"]["route_keywords"] = {
            "openhuman_keywords": openhuman_keywords,
            "llm_keywords": llm_keywords,
        }
        self.save()

    # ========== 上下文/记忆共享 ==========

    def update_context(self, summary: str) -> None:
        """更新最近对话摘要。"""
        self._state["context"]["recent_summary"] = summary[:500]
        self._state["context"]["session_count"] = (
            self._state["context"].get("session_count", 0) + 1
        )
        self.save()

    def add_user_preference(self, preference: str) -> None:
        """添加用户偏好。"""
        prefs = self._state["memory"]["user_preferences"]
        if preference not in prefs:
            prefs.append(preference)
            self.save()
            logger.info("用户偏好已记录: %s", preference)

    def add_key_fact(self, fact: str) -> None:
        """添加关键事实。"""
        facts = self._state["memory"]["key_facts"]
        if fact not in facts:
            facts.append(fact)
            self.save()

    # ========== 同步到 OpenHuman ==========

    async def sync_to_openhuman(self) -> dict:
        """将共享状态同步到 OpenHuman。

        - 用户偏好/人格设定 → memory_kv_set
        - 进化 prompt → agent_registry_update（由 EvolutionConsumer 处理）
        - 路由关键词 → memory_kv_set

        Returns:
            同步统计
        """
        if self.oh is None:
            return {"synced": 0, "reason": "no_adapter"}

        stats = {"synced": 0, "errors": 0}

        # 1. 用户偏好 → memory_kv_set
        prefs = self._state["memory"]["user_preferences"]
        if prefs:
            try:
                await self.oh._rpc_call(
                    "openhuman.memory_kv_set",
                    {
                        "namespace": "inputmethod",
                        "key": "user_preferences",
                        "value": json.dumps(prefs, ensure_ascii=False),
                    },
                )
                stats["synced"] += 1
            except Exception as e:
                logger.debug("同步用户偏好到 OpenHuman 失败: %s", e)
                stats["errors"] += 1

        # 2. 人格设定 → memory_kv_set
        persona = self._state["memory"]["persona_settings"]
        if persona:
            try:
                await self.oh._rpc_call(
                    "openhuman.memory_kv_set",
                    {
                        "namespace": "inputmethod",
                        "key": "persona_settings",
                        "value": json.dumps(persona, ensure_ascii=False),
                    },
                )
                stats["synced"] += 1
            except Exception as e:
                logger.debug("同步人格设定到 OpenHuman 失败: %s", e)
                stats["errors"] += 1

        # 3. 最近对话摘要 → memory_kv_set
        summary = self._state["context"]["recent_summary"]
        if summary:
            try:
                await self.oh._rpc_call(
                    "openhuman.memory_kv_set",
                    {
                        "namespace": "inputmethod",
                        "key": "recent_context",
                        "value": summary,
                    },
                )
                stats["synced"] += 1
            except Exception as e:
                logger.debug("同步对话摘要到 OpenHuman 失败: %s", e)
                stats["errors"] += 1

        # 4. 进化产物 → memory_kv_set（供 OpenHuman orchestrator 读取）
        evolution = self._state["evolution"]
        try:
            await self.oh._rpc_call(
                "openhuman.memory_kv_set",
                {
                    "namespace": "inputmethod",
                    "key": "evolution_state",
                    "value": json.dumps(evolution, ensure_ascii=False),
                },
            )
            stats["synced"] += 1
        except Exception as e:
            logger.debug("同步进化状态到 OpenHuman 失败: %s", e)
            stats["errors"] += 1

        if stats["synced"] > 0:
            logger.info("共享状态已同步到 OpenHuman: %d 项", stats["synced"])

        return stats

    # ========== 从 OpenHuman 读取 ==========

    async def sync_from_openhuman(self) -> dict:
        """从 OpenHuman 读取记忆，更新共享状态。

        - memory_kv_get 读取 inputmethod namespace 的数据
        - memory_tree_recall 查询关键记忆

        Returns:
            同步统计
        """
        if self.oh is None:
            return {"synced": 0, "reason": "no_adapter"}

        stats = {"synced": 0, "errors": 0}

        # 1. 读取 OpenHuman 中存储的 inputmethod 数据（回环检查）
        for key in ("user_preferences", "persona_settings", "recent_context"):
            try:
                result = await self.oh._rpc_call(
                    "openhuman.memory_kv_get",
                    {"namespace": "inputmethod", "key": key},
                )
                if result and result.get("value"):
                    stats["synced"] += 1
            except Exception as e:
                logger.debug("从 OpenHuman 读取 %s 失败: %s", key, e)
                stats["errors"] += 1

        # 2. 查询 OpenHuman 的记忆树（如果有）
        try:
            result = await self.oh._rpc_call(
                "openhuman.memory_tree_recall",
                {"query": "用户偏好 人格设定", "limit": 5},
            )
            if result:
                # 将 OpenHuman 的记忆摘要添加到 key_facts
                memories = result if isinstance(result, list) else [result]
                for mem in memories[:3]:
                    if isinstance(mem, dict):
                        text = mem.get("text", mem.get("content", ""))
                        if text and text not in self._state["memory"]["key_facts"]:
                            self._state["memory"]["key_facts"].append(text[:200])
                stats["synced"] += 1
        except Exception as e:
            logger.debug("从 OpenHuman memory_tree 读取失败: %s", e)
            stats["errors"] += 1

        if stats["synced"] > 0:
            self.save()
            logger.info("从 OpenHuman 同步记忆: %d 项", stats["synced"])

        return stats

    # ========== 读取接口（inputmethod 候选生成器调用） ==========

    def get_persona_overrides(self, persona_id: str = "cat") -> list[str]:
        """获取人格补正 prompt 覆盖列表（按人格 ID 过滤）。"""
        overrides = self._state["evolution"]["persona_overrides"]
        return [
            item["prompt"]
            for item in overrides
            if item.get("persona_id", "cat") == persona_id
        ]

    def get_behavior_tuning(self, key: str, default=None):
        """获取行为调优参数。"""
        return self._state["evolution"]["behavior_tuning"].get(key, default)

    def get_route_keywords(self) -> dict:
        """获取路由关键词。"""
        return self._state["evolution"]["route_keywords"]

    def get_user_preferences(self) -> list[str]:
        """获取用户偏好列表。"""
        return self._state["memory"]["user_preferences"]

    def get_recent_context(self) -> str:
        """获取最近对话摘要。"""
        return self._state["context"]["recent_summary"]
