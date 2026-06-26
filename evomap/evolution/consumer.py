"""进化产物消费者 — 解析 GEP 产物并通过 RPC 直接应用到 OpenHuman。

消费流程:
    genes.json → 解析 Gene 类型 → 通过 RPC 直接更新 OpenHuman Agent 配置

Gene 类型:
    prompt_update    — 通过 agent_registry_update 追加到 Agent system prompt
    behavior_tuning  — 通过 inference_update_model_settings 调整运行时参数
    skill_suggestion  — 通过 skill_registry_install 安装技能

依赖: openhuman_adapter.OpenHumanAdapter

进化闭环：
    Evolver 产生 Gene → EvolutionManager 轮询 → EvolutionConsumer 消费
    → 通过 RPC 直接应用到 OpenHuman → OpenHuman 行为改变 → 用户反馈
    → FileMemory 记录 → Evolver 读取信号 → 产生新 Gene（闭环）
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..adapters.openhuman_adapter import OpenHumanAdapter

logger = logging.getLogger(__name__)

# Skills 输出目录（同时写文件作为备份）
_DEFAULT_SKILLS_DIR = Path("data/skills")

# 进化 prompt 累积文件：记录所有已应用的 prompt_update 内容
# 按人格 ID 区分（cat / business 等），实现人格间进化产物隔离
_EVOLVED_PROMPT_DIR = Path("data/memory")


def _get_evolved_prompt_file(persona_id: str = "cat") -> Path:
    """获取指定人格的进化 prompt 文件路径。"""
    return _EVOLVED_PROMPT_DIR / f"evolved_prompt_{persona_id}.md"


class EvolutionConsumer:
    """消费 GEP 进化产物 → 通过 RPC 直接更新 OpenHuman Agent 配置。

    同时将进化产物写入 SharedBridge，让 inputmethod 候选生成器也能读取，
    实现 OpenHuman 和 inputmethod 的进化共享。

    调用示例::

        consumer = EvolutionConsumer(oh_adapter)
        await consumer.consume_genes(genes)
    """

    def __init__(
        self,
        oh: "OpenHumanAdapter",
        skills_dir: str | Path | None = None,
        shared_bridge=None,
    ):
        self.oh = oh
        self._skills_dir = Path(skills_dir) if skills_dir else _DEFAULT_SKILLS_DIR
        # 当前人格 ID（默认 cat）
        self._persona_id = "cat"
        # 已应用的进化 prompt（从文件恢复，避免重启丢失）
        # 按人格 ID 隔离：cat 和 business 各自独立
        self._evolved_prompts: dict[str, str] = {}
        self._evolved_prompt = self._load_evolved_prompt()
        # 共享桥接器：让 inputmethod 也能读取进化产物
        if shared_bridge is not None:
            self._bridge = shared_bridge
        else:
            try:
                from ..pipeline.shared_bridge import SharedBridge
                self._bridge = SharedBridge(oh)
            except Exception:
                self._bridge = None

    def set_persona(self, persona_id: str) -> None:
        """切换当前人格 ID，后续进化产物将写入对应人格的文件。"""
        self._persona_id = persona_id
        self._evolved_prompt = self._load_evolved_prompt()
        logger.info("EvolutionConsumer 切换人格: %s", persona_id)

    async def consume_genes(self, genes: list[dict]) -> dict:
        """处理一批进化 Gene。

        Args:
            genes: Gene 列表，每个 Gene 至少含 type 字段。

        Returns:
            处理摘要: {"updated": N, "skipped": N, "errors": N}
        """
        summary = {"updated": 0, "skipped": 0, "errors": 0}
        for gene in genes:
            gene_type = gene.get("type", "")
            try:
                if gene_type == "prompt_update":
                    await self._handle_prompt_update(gene)
                    summary["updated"] += 1
                elif gene_type == "behavior_tuning":
                    await self._handle_behavior_tuning(gene)
                    summary["updated"] += 1
                elif gene_type == "skill_suggestion":
                    await self._handle_skill_suggestion(gene)
                    summary["updated"] += 1
                else:
                    logger.debug("未知 Gene 类型，跳过: %s", gene_type)
                    summary["skipped"] += 1
            except Exception as e:
                logger.error(
                    "处理 Gene 失败: type=%s id=%s error=%s",
                    gene_type,
                    gene.get("id", "?"),
                    e,
                )
                summary["errors"] += 1
        return summary

    async def _handle_prompt_update(self, gene: dict) -> None:
        """处理 prompt_update 类型的 Gene。

        通过 agent_registry_update RPC 将进化内容追加到 orchestrator 的 system_prompt。
        这打通了进化闭环：Evolver 产生 prompt_update Gene → 直接应用到 OpenHuman。
        """
        agent_id = gene.get("agent_id", "orchestrator")
        prompt = gene.get("content", gene.get("prompt", ""))

        if not prompt or not prompt.strip():
            logger.warning("prompt_update Gene 无内容，跳过")
            return

        logger.info(
            "应用进化 prompt: agent=%s prompt_len=%d", agent_id, len(prompt)
        )

        # 累积进化 prompt（避免覆盖之前的进化内容）
        self._evolved_prompt += f"\n\n## 进化指令 ({gene.get('id', 'unknown')})\n{prompt}\n"
        self._save_evolved_prompt()

        # 同步到 SharedBridge（让 inputmethod 候选生成器也能读取）
        # 按人格 ID 隔离
        if self._bridge is not None:
            try:
                self._bridge.apply_persona_override(
                    prompt=prompt,
                    gene_id=gene.get("id", ""),
                    persona_id=self._persona_id,
                )
            except Exception as e:
                logger.debug("写入 SharedBridge 失败: %s", e)

        # 通过 RPC 直接更新 orchestrator 的 system_prompt
        if agent_id == "orchestrator":
            await self._update_orchestrator_prompt()
        else:
            # 其他 agent 也通过 RPC 更新
            try:
                await self.oh._rpc_call(
                    "openhuman.agent_registry_update",
                    {
                        "id": agent_id,
                        "system_prompt": prompt,
                    },
                )
                logger.info("Agent %s system_prompt 已通过 RPC 更新", agent_id)
            except Exception as e:
                logger.warning("通过 RPC 更新 %s prompt 失败: %s", agent_id, e)
                # 降级：写文件作为备份
                self._write_to_file(f"agent_prompts/{agent_id}.md", prompt)

    async def _update_orchestrator_prompt(self) -> None:
        """更新 orchestrator 的 system_prompt，合并基础指令 + 进化指令。"""
        try:
            # 导入基础 system_prompt
            from ..adapters.openhuman_adapter import (
                _ORCHESTRATOR_SYSTEM_PROMPT,
                _ORCHESTRATOR_TOOL_ALLOWLIST,
                _ORCHESTRATOR_TOOL_DENYLIST,
            )

            # 合并基础指令 + 进化指令
            full_prompt = _ORCHESTRATOR_SYSTEM_PROMPT
            if self._evolved_prompt.strip():
                full_prompt += f"\n\n【进化指令（由 Evolver 自动生成）】\n{self._evolved_prompt}"

            await self.oh._rpc_call(
                "openhuman.agent_registry_update",
                {
                    "id": "orchestrator",
                    "system_prompt": full_prompt,
                    "tool_allowlist": _ORCHESTRATOR_TOOL_ALLOWLIST,
                    "tool_denylist": _ORCHESTRATOR_TOOL_DENYLIST,
                },
            )
            logger.info(
                "orchestrator system_prompt 已通过 RPC 更新（含 %d 字符进化指令）",
                len(self._evolved_prompt),
            )
        except Exception as e:
            logger.warning("通过 RPC 更新 orchestrator prompt 失败: %s", e)

    async def _handle_behavior_tuning(self, gene: dict) -> None:
        """处理 behavior_tuning 类型的 Gene。

        通过 inference_update_model_settings RPC 调整 OpenHuman 运行时参数。
        支持的参数：temperature, max_tokens, default_model 等。
        """
        config_key = gene.get("config_key", "")
        config_value = gene.get("config_value")

        if not config_key:
            logger.warning("behavior_tuning Gene 缺少 config_key，跳过")
            return

        logger.info("应用 Agent 配置: key=%s value=%s", config_key, config_value)

        # 同步到 SharedBridge（让 inputmethod 也能读取行为调优参数）
        if self._bridge is not None:
            try:
                self._bridge.apply_behavior_tuning(config_key, config_value)
            except Exception as e:
                logger.debug("写入 SharedBridge 失败: %s", e)

        # 通过 RPC 直接应用可识别的配置
        applied = False
        try:
            if config_key in ("temperature", "max_tokens", "top_p", "frequency_penalty"):
                # 模型参数：通过 inference_update_model_settings
                params = {config_key: config_value}
                await self.oh._rpc_call(
                    "openhuman.inference_update_model_settings", params
                )
                logger.info("模型参数 %s=%s 已通过 RPC 应用", config_key, config_value)
                applied = True
            elif config_key == "default_model":
                # 切换默认模型
                await self.oh._rpc_call(
                    "openhuman.inference_update_model_settings",
                    {"default_model": config_value},
                )
                logger.info("默认模型已切换为: %s", config_value)
                applied = True
            elif config_key.startswith("tool_"):
                # 工具配置：通过 agent_registry_update 调整 allowlist/denylist
                logger.info("工具配置 %s 暂不支持自动应用，记录到文件", config_key)
            else:
                logger.info("未知配置项 %s，记录到文件", config_key)
        except Exception as e:
            logger.warning("通过 RPC 应用配置 %s 失败: %s", config_key, e)

        # 同时写文件作为备份和审计
        import json
        tuning_path = Path("data/behavior_tuning.json")
        tuning_path.parent.mkdir(parents=True, exist_ok=True)
        existing: dict = {}
        if tuning_path.exists():
            try:
                existing = json.loads(tuning_path.read_text(encoding="utf-8"))
            except Exception:
                existing = {}
        existing[config_key] = config_value
        existing.setdefault("_applied_via_rpc", [])
        if applied:
            existing["_applied_via_rpc"].append(config_key)
        tuning_path.write_text(
            json.dumps(existing, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    async def _handle_skill_suggestion(self, gene: dict) -> None:
        """处理 skill_suggestion 类型的 Gene。

        优先通过 skill_registry_install RPC 安装技能；
        同时写文件到 data/skills/ 作为备份。
        """
        skill_name = gene.get("name", gene.get("skill_name", "evolved_skill"))
        skill_content = gene.get("content", gene.get("skill_content", ""))

        if not skill_content or not skill_content.strip():
            logger.warning("skill_suggestion Gene 无内容，跳过")
            return

        # 同步到 SharedBridge（让 inputmethod 也能读取技能建议）
        if self._bridge is not None:
            try:
                self._bridge.apply_skill(skill_name, skill_content)
            except Exception as e:
                logger.debug("写入 SharedBridge 失败: %s", e)

        # 尝试通过 RPC 安装技能
        try:
            await self.oh._rpc_call(
                "openhuman.skill_registry_install",
                {
                    "name": skill_name,
                    "content": skill_content,
                    "source": "evolver",
                },
            )
            logger.info("技能 %s 已通过 RPC 安装到 OpenHuman", skill_name)
        except Exception as e:
            logger.debug("通过 RPC 安装技能 %s 失败: %s（降级为文件方式）", skill_name, e)

        # 同时写文件作为备份
        self._skills_dir.mkdir(parents=True, exist_ok=True)
        skill_path = self._skills_dir / f"{skill_name}.md"
        existing = ""
        if skill_path.exists():
            existing = skill_path.read_text(encoding="utf-8")
        if skill_content.strip() not in existing:
            new_content = existing + "\n\n---\n" + skill_content if existing else skill_content
            skill_path.write_text(new_content, encoding="utf-8")
            logger.info("技能建议已保存: %s", skill_path)

    # ========== 进化日志 ==========

    async def consume_events(self, events: list[dict]) -> None:
        """处理进化事件日志。

        主要用于记录和统计，不产生直接效果。
        """
        if not events:
            return
        types = {}
        for evt in events:
            t = evt.get("type", "unknown")
            types[t] = types.get(t, 0) + 1
        logger.info("进化事件摘要: %s", types)

    async def consume_capsules(self, capsules: list[dict]) -> None:
        """处理进化胶囊（成功进化的快照）。"""
        if not capsules:
            return
        logger.info("收到 %d 个进化胶囊", len(capsules))
        for cap in capsules:
            cap_id = cap.get("id", "?")
            cap_desc = cap.get("description", cap.get("desc", ""))
            logger.info("  - Capsule %s: %s", cap_id, cap_desc[:80])

    # ========== 进化 prompt 持久化 ==========

    def _load_evolved_prompt(self) -> str:
        """从文件恢复已应用的进化 prompt（按当前人格 ID）。"""
        try:
            prompt_file = _get_evolved_prompt_file(self._persona_id)
            if prompt_file.exists():
                content = prompt_file.read_text(encoding="utf-8")
                self._evolved_prompts[self._persona_id] = content
                return content
        except Exception as e:
            logger.debug("加载进化 prompt 失败 (persona=%s): %s", self._persona_id, e)
        return ""

    def _save_evolved_prompt(self) -> None:
        """保存进化 prompt 到文件（按当前人格 ID）。"""
        try:
            prompt_file = _get_evolved_prompt_file(self._persona_id)
            prompt_file.parent.mkdir(parents=True, exist_ok=True)
            prompt_file.write_text(self._evolved_prompt, encoding="utf-8")
            self._evolved_prompts[self._persona_id] = self._evolved_prompt
        except Exception as e:
            logger.warning("保存进化 prompt 失败 (persona=%s): %s", self._persona_id, e)

    # ========== 辅助方法 ==========

    def _write_to_file(self, filename: str, content: str) -> None:
        """将内容写入 data 目录中的文件（降级备份）。"""
        p = Path("data") / filename
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        logger.info("内容已写入文件: %s", p)
