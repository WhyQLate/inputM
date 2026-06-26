"""候选生成模块 — 基于 LLM 进行人格化补正，接入 OpenHuman 智能体。

数据流: STT 文本 → 上下文增强 → LLM 人格补正 → 候选

候选类型:
    1. 原话：STT 识别原文
    2. 人格补正：用指定人格（默认猫娘）的语气重新表达

意见反馈流程:
    用户对人格补正不满意时，可再次语音输入意见。
    如果意见需要执行操作（查阅数据、搜索等），通过 OpenHuman Agent
    执行操作，将结果与补正结合，得到更好的结果。

依赖:
    evomap.adapters.llm_adapter.LLMAdapter
    evomap.adapters.file_memory.FileMemory
    evomap.adapters.openhuman_adapter.OpenHumanAdapter
    evomap.pipeline.context.enrich_message_with_context
    inputmethod.config.InputMethodConfig
"""
from __future__ import annotations

import logging
import os
import subprocess
from dataclasses import dataclass
from typing import Any, AsyncIterator

from evomap.adapters.llm_adapter import LLMAdapter, LLMError
from evomap.adapters.file_memory import FileMemory
from evomap.adapters.openhuman_adapter import OpenHumanAdapter, OpenHumanError
from evomap.pipeline.context import enrich_message_with_context
from inputmethod.config import InputMethodConfig

logger = logging.getLogger(__name__)


@dataclass
class Candidate:
    """候选文本数据类。

    Attributes:
        text: 候选文本内容。
        label: 候选标签（原话/人格补正/意见/操作）。
        is_op: 是否为 Agent 操作项候选，默认 False。
    """
    text: str
    label: str
    is_op: bool = False


# 人格补正 prompt：用指定人格的语气重新表达用户输入
# 使用 {style_hint} 占位符，由 _get_persona_prompt 动态填充
_PERSONA_PROMPT = """你是一个智能输入法助手，拥有"{persona}"人格。请对下面的用户语音输入文本进行人格化补正，用{persona}的语气和口吻重新表达。

用户输入（STT 识别原文）：
{user_text}

要求：
1. 保留原意，不要增删实质内容
2. 使用{persona}的语气和口吻（{style_hint}）
3. 自然流畅，不要过度夸张
4. 直接返回补正后的文本，不要包含任何解释、引号或前缀

补正后的文本："""

# 意见反馈 prompt：根据用户意见重新生成人格补正
_FEEDBACK_PROMPT = """你是一个智能输入法助手，拥有"{persona}"人格。

用户原始输入：
{original_text}

你之前的补正：
{previous_correction}

用户对补正的意见：
{feedback}

请根据用户的意见，重新用{persona}的语气对原始输入进行人格化补正。
直接返回补正后的文本，不要包含任何解释、引号或前缀。

补正后的文本："""

# 带 Agent 结果的意见反馈 prompt：将 Agent 执行结果融入补正
_FEEDBACK_WITH_AGENT_PROMPT = """你是一个智能输入法助手，拥有"{persona}"人格。

用户原始输入：
{original_text}

你之前的补正：
{previous_correction}

用户对补正的意见：
{feedback}

智能体执行结果：
{agent_result}

请根据用户的意见和智能体执行结果，重新用{persona}的语气对原始输入进行人格化补正。
如果智能体结果提供了有用信息，可以适当融入补正中，使补正更准确、更丰富。
直接返回补正后的文本，不要包含任何解释、引号或前缀。

补正后的文本："""

# 操作意图判断 prompt：判断意见是否需要执行操作
_ACTION_INTENT_PROMPT = """判断用户的意见是否需要执行实际操作（如查阅数据、搜索信息、运行命令、读取文件等）。

用户意见：{feedback}

规则：
- 如果意见涉及需要外部信息或执行动作（如"查一下天气"、"搜索XX"、"看看XX文件"），回答 YES
- 如果意见只是关于补正风格、语气、用词的调整（如"别加那么多喵"、"正式一点"），回答 NO

只回答 YES 或 NO，不要包含其他内容。"""


class CandidateGenerator:
    """候选生成器 — 调用 LLM 进行人格化补正，接入 OpenHuman 智能体。

    调用示例::

        gen = CandidateGenerator(llm, memory, config, openhuman=oh)
        # 流式生成
        async for chunk in gen.generate_persona_correction_stream("今天天气不错", "session_1"):
            print(chunk, end="", flush=True)
    """

    def __init__(
        self,
        llm: LLMAdapter,
        memory: FileMemory | None = None,
        config: InputMethodConfig | None = None,
        openhuman: OpenHumanAdapter | None = None,
    ):
        self._llm = llm
        self._memory = memory
        self._config = config or InputMethodConfig()
        self._openhuman = openhuman
        self._openhuman_process: asyncio.subprocess.Process | None = None
        # 共享桥接器：读取进化产物（人格补正覆盖、行为调优等）
        self._bridge = None
        try:
            from evomap.pipeline.shared_bridge import SharedBridge
            self._bridge = SharedBridge()
        except Exception:
            pass

    def switch_persona(self, persona_id: str) -> None:
        """切换人格（更新配置中的 persona_id）。

        Args:
            persona_id: 人格 ID（如 "cat"、"business"）。
        """
        import os
        os.environ["PERSONA_ID"] = persona_id
        try:
            info = self._config.get_persona_info(persona_id)
            os.environ["PERSONA"] = info.get("name", persona_id)
        except Exception:
            pass
        logger.info("已切换人格: %s", persona_id)

    def _get_style_hint(self) -> str:
        """获取当前人格的风格提示。"""
        try:
            info = self._config.get_persona_info()
            return info.get("style_hint", "")
        except Exception:
            return ""

    def _get_persona_prompt(self, persona: str, user_text: str) -> str:
        """构建人格补正 prompt，合并进化覆盖。

        如果 SharedBridge 中有人格补正覆盖，将其追加到基础 prompt 后。
        进化覆盖按人格 ID 隔离（cat 和 business 各自独立）。
        """
        prompt = _PERSONA_PROMPT.format(
            persona=persona,
            user_text=user_text,
            style_hint=self._get_style_hint(),
        )

        # 追加进化覆盖（来自 Evolver 的 prompt_update Gene）
        # 按人格 ID 隔离：cat 和 business 各自读取自己的进化产物
        if self._bridge is not None:
            try:
                overrides = self._bridge.get_persona_overrides(
                    persona_id=self._config.current_persona_id
                )
                if overrides:
                    prompt += "\n\n【进化指令（由 Evolver 自动生成）】\n"
                    prompt += "\n".join(overrides)
            except Exception:
                pass

        # 追加场景感知提示（来自前台窗口分析）
        # 让 LLM 知道用户当前在哪个应用中，补正更贴合场景
        try:
            from inputmethod.agent.context_sensing import build_scene_hint_for_llm
            scene_hint = build_scene_hint_for_llm()
            if scene_hint:
                prompt += "\n\n" + scene_hint
        except Exception:
            pass

        return prompt

    async def generate(
        self,
        text: str,
        session_id: str,
    ) -> list[Candidate]:
        """生成候选列表（非流式，返回原话 + 人格补正）。

        Args:
            text: STT 识别原文。
            session_id: 会话 ID，用于上下文检索。

        Returns:
            候选列表：[原话, 人格补正]。LLM 不可用时仅返回原话。
        """
        candidates: list[Candidate] = [Candidate(text=text, label="原话")]

        if not text or not text.strip():
            return candidates

        # 上下文增强
        enriched_text = await self._enrich(text, session_id)

        # 人格补正
        try:
            prompt = self._get_persona_prompt(
                persona=self._config.persona,
                user_text=enriched_text,
            )
            reply = await self._llm.chat_single(prompt, temperature=0.5)
            if reply and reply.strip():
                candidates.append(
                    Candidate(text=reply.strip(), label="人格补正")
                )
        except LLMError as e:
            logger.warning("LLM 不可用，降级为仅返回原话候选: %s", e)
        except Exception as e:
            logger.exception("人格补正生成失败: %s", e)

        return candidates

    async def generate_persona_correction_stream(
        self,
        text: str,
        session_id: str,
        feedback: str | None = None,
        previous_correction: str | None = None,
        on_progress: Any = None,
    ) -> AsyncIterator[str]:
        """流式生成人格补正文本，逐块 yield 增量内容。

        意见反馈模式下，如果意见需要执行操作，会先通过 OpenHuman Agent
        执行操作，获取结果后再生成补正。

        Args:
            text: STT 识别原文。
            session_id: 会话 ID，用于上下文检索。
            feedback: 用户对上次补正的意见（意见反馈模式时提供）。
            previous_correction: 上次的补正文本（意见反馈模式时提供）。

        Yields:
            str: 人格补正文本的增量片段。
        """
        if not text or not text.strip():
            return

        # 构建 prompt
        if feedback and previous_correction:
            # 意见反馈模式：检查是否需要执行操作
            agent_result = await self._try_agent_action(
                feedback, session_id, on_progress=on_progress
            )

            if agent_result:
                # 有 Agent 结果：使用带 Agent 结果的 prompt
                prompt = _FEEDBACK_WITH_AGENT_PROMPT.format(
                    persona=self._config.persona,
                    original_text=text,
                    previous_correction=previous_correction,
                    feedback=feedback,
                    agent_result=agent_result,
                )
            else:
                # 无 Agent 结果或不需要操作：使用普通反馈 prompt
                prompt = _FEEDBACK_PROMPT.format(
                    persona=self._config.persona,
                    original_text=text,
                    previous_correction=previous_correction,
                    feedback=feedback,
                )
        else:
            # 正常模式：上下文增强
            enriched_text = await self._enrich(text, session_id)
            prompt = _PERSONA_PROMPT.format(
                persona=self._config.persona,
                user_text=enriched_text,
                style_hint=self._get_style_hint(),
            )

        # 流式调用 LLM
        try:
            async for chunk in self._llm.chat_single_stream(
                prompt, temperature=0.5
            ):
                yield chunk
        except LLMError as e:
            logger.warning("LLM 流式调用失败: %s", e)
        except Exception as e:
            logger.exception("流式人格补正生成失败: %s", e)

    async def _try_agent_action(
        self, feedback: str, session_id: str, on_progress: Any = None
    ) -> str | None:
        """检查意见是否需要执行操作，如果需要则通过 Agent 执行。

        优先级：
            1. LLM function calling（配备日期/搜索等工具，快速）
            2. 当工具不足/失败或 LLM 自述无法处理时，唤起 OpenHuman Agent
            3. OpenHuman 也无法处理时，查询 EvoMap Hub 是否有相关资产

        Args:
            feedback: 用户意见文本。
            session_id: 会话 ID，用作 OpenHuman 线程 ID。
            on_progress: 进度回调。

        Returns:
            Agent 执行结果文本，如果不需要执行或执行失败则返回 None。
        """
        # 1. 判断是否需要执行操作
        if on_progress is not None:
            try:
                on_progress("正在理解意图…")
            except Exception:
                pass
        try:
            intent_prompt = _ACTION_INTENT_PROMPT.format(feedback=feedback)
            intent_reply = await self._llm.chat_single(
                intent_prompt, temperature=0.0, max_tokens=10
            )
            needs_action = intent_reply.strip().upper().startswith("YES")
            logger.info(
                "[OVERLAY] 意图判断: feedback=%r reply=%r needs_action=%s",
                feedback[:50], intent_reply, needs_action,
            )
        except Exception as e:
            logger.warning("操作意图判断失败: %s", e)
            return None

        if not needs_action:
            logger.info("[OVERLAY] 意见不需要执行操作，不唤起 OpenHuman")
            return None

        # 2. 先尝试 LLM function calling（快速路径）
        llm_result: str | None = None
        tool_failures = 0
        llm_cannot_handle = False
        if on_progress is not None:
            try:
                on_progress("正在思考…")
            except Exception:
                pass
        logger.info("使用 LLM 工具调用处理意见: %s", feedback[:50])
        try:
            from inputmethod.agent.tools import TOOL_DEFINITIONS, get_tool_executor

            tool_result = await self._llm.chat_with_tools(
                message=feedback,
                tools=TOOL_DEFINITIONS,
                tool_executor=get_tool_executor(),
                system_prompt=(
                    "你是一个智能助手，可以使用工具获取外部信息。"
                    "根据用户的问题，调用合适的工具获取信息，"
                    "然后给出简洁、准确的回答。"
                ),
                temperature=0.3,
                max_tokens=500,
            )
            llm_result = (tool_result.get("content") or "").strip() or None
            tool_failures = tool_result.get("tool_failures", 0)
            if llm_result:
                logger.info(
                    "LLM 工具调用结果 (failures=%d): %s",
                    tool_failures, llm_result[:100],
                )
                # 检测 LLM 自述无法处理（即使工具调用没失败）
                llm_cannot_handle = _llm_says_cannot(llm_result)
                if llm_cannot_handle:
                    logger.info("LLM 自述无法处理，将尝试 OpenHuman")
        except Exception as e:
            logger.warning("LLM 工具调用失败: %s", e)

        # 3. 如果工具调用全部成功且 LLM 能处理，直接返回 LLM 结果
        if tool_failures == 0 and llm_result and not llm_cannot_handle:
            logger.info("[OVERLAY] LLM 工具调用成功，不唤起 OpenHuman")
            return llm_result

        # 4. 工具不足/失败或 LLM 无法处理，尝试唤起 OpenHuman Agent
        logger.info(
            "[OVERLAY] 准备唤起 OpenHuman (tool_failures=%d, llm_cannot_handle=%s, has_llm_result=%s)",
            tool_failures, llm_cannot_handle, bool(llm_result),
        )
        if on_progress is not None:
            try:
                # 特殊信号：通知 UI OpenHuman 被唤起，切换人格补正行为 → 按钮
                logger.info("[OVERLAY] 发送 __openhuman_start__ 信号给 UI")
                on_progress("__openhuman_start__")
                on_progress("正在调用 OpenHuman…")
            except Exception as e:
                logger.warning("[OVERLAY] 发送 __openhuman_start__ 失败: %s", e)
        logger.info(
            "LLM 无法处理 (failures=%d, cannot=%s)，尝试唤起 OpenHuman Agent",
            tool_failures, llm_cannot_handle,
        )
        oh_result = await self._try_openhuman(
            feedback, session_id, on_progress=on_progress
        )
        if oh_result:
            # 检测 OpenHuman 是否也自述无法处理
            if not _agent_says_cannot(oh_result):
                return oh_result
            logger.info("OpenHuman 也自述无法处理，将查询 EvoMap Hub")
        else:
            logger.info("OpenHuman 无结果，将查询 EvoMap Hub")

        # 5. OpenHuman 也无法处理，查询 EvoMap Hub 是否有相关资产
        if on_progress is not None:
            try:
                on_progress("正在查询 EvoMap Hub…")
            except Exception:
                pass
        evomap_result = await self._try_evomap_hub(feedback)
        if evomap_result:
            return evomap_result

        # 6. EvoMap Hub 也无结果，返回 LLM 的降级结果
        return llm_result

    async def _try_openhuman(
        self, feedback: str, session_id: str, on_progress: Any = None
    ) -> str | None:
        """尝试通过 OpenHuman Agent 处理请求。

        如果 OpenHuman 适配器不存在，尝试自动启动服务。
        使用带时间戳的唯一 thread_id，避免与之前的请求冲突导致
        "Cancelled by newer request"。
        """
        # 1. 确保 OpenHuman 适配器可用
        adapter = self._openhuman
        if adapter is None:
            # 尝试自动启动 OpenHuman 服务
            adapter = await self._try_start_openhuman()

        if adapter is None or not self._config.openhuman_enabled:
            logger.warning("OpenHuman 不可用，无法处理请求")
            return None

        # 2. 使用带时间戳的唯一 thread_id，避免与之前的请求冲突
        import time as _time
        thread_id = f"inputmethod_{session_id}_{int(_time.time())}"

        # 3. 通过 OpenHuman Agent 执行操作（不设超时，后台处理项模式下用户容忍长延迟）
        logger.info("调用 OpenHuman Agent (thread=%s): %s", thread_id, feedback[:50])
        try:
            result = await adapter.send_message(
                thread_id=thread_id,
                content=feedback,
                agent_id=self._config.openhuman_agent_id or None,
                timeout=86400.0,  # 24 小时（实质不限制），用户通过桌宠头顶处理项跟踪进度
                on_progress=on_progress,
            )
            if result and result.strip():
                logger.info("OpenHuman Agent 结果: %s", result[:100])
                return result.strip()
        except OpenHumanError as e:
            logger.warning("OpenHuman Agent 执行失败: %s", e)
        except Exception as e:
            logger.exception("Agent 操作异常: %s", e)

        return None

    async def _try_start_openhuman(self) -> OpenHumanAdapter | None:
        """尝试自动启动 OpenHuman 服务并创建适配器。

        查找 openhuman 二进制文件，启动后台服务，等待端口就绪。
        """
        import asyncio
        import shutil
        import socket
        from urllib.parse import urlparse

        base_url = self._config.openhuman_base_url
        auth_token = self._config.openhuman_auth_token

        if not auth_token:
            logger.warning("OpenHuman AUTH_TOKEN 未配置，无法自动启动")
            return None

        # 1. 检查服务是否已在运行
        parsed = urlparse(base_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 7789

        if await self._check_port(host, port):
            # 服务已在运行，创建适配器
            adapter = OpenHumanAdapter(base_url=base_url, auth_token=auth_token)
            try:
                if await adapter.health_check():
                    self._openhuman = adapter
                    logger.info("OpenHuman 服务已在运行，适配器已创建")
                    return adapter
            except Exception:
                pass

        # 2. 查找 openhuman 二进制文件
        binary = shutil.which("openhuman")
        if binary is None:
            # 检查常见路径
            from pathlib import Path
            candidates = [
                Path.home() / ".cargo" / "bin" / "openhuman.exe",
                Path.home() / ".cargo" / "bin" / "openhuman",
            ]
            # 可选：通过环境变量 OPENHUMAN_BINARY 指定自定义路径
            env_binary = os.environ.get("OPENHUMAN_BINARY")
            if env_binary:
                candidates.insert(0, Path(env_binary))
            for c in candidates:
                if c.exists():
                    binary = str(c)
                    break

        if binary is None:
            logger.warning(
                "未找到 openhuman 二进制文件，无法自动启动。"
                "请运行 `npm install -g openhuman` 或 `cargo build --release`"
            )
            return None

        # 3. 启动 OpenHuman 服务（后台进程）
        logger.info("尝试自动启动 OpenHuman 服务: %s run", binary)
        # CREATE_NO_WINDOW 定义在 subprocess 模块（非 asyncio.subprocess），
        # 用 getattr 守卫，避免 Windows 上子进程弹出控制台黑窗。
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            process = await asyncio.create_subprocess_exec(
                binary, "run",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
                creationflags=creationflags,
            )
        except Exception as e:
            logger.warning("OpenHuman 服务启动失败: %s", e)
            return None

        # 4. 等待服务就绪（最多 20 秒）
        for i in range(20):
            await asyncio.sleep(1)
            if await self._check_port(host, port):
                adapter = OpenHumanAdapter(base_url=base_url, auth_token=auth_token)
                try:
                    if await adapter.health_check():
                        self._openhuman = adapter
                        self._openhuman_process = process  # 保存引用，退出时回收
                        logger.info("OpenHuman 服务已自动启动 (等待 %ds)", i + 1)
                        return adapter
                except Exception:
                    continue

        # 启动超时，读取 stderr 日志
        logger.warning("OpenHuman 服务启动超时（20s）")
        await self._terminate_process(process)

        return None

    @staticmethod
    async def _terminate_process(process: asyncio.subprocess.Process) -> None:
        """优雅终止子进程：terminate → wait(5s) → kill。"""
        try:
            process.terminate()
        except ProcessLookupError:
            return
        except Exception:
            pass
        try:
            await asyncio.wait_for(process.wait(), timeout=5.0)
        except asyncio.TimeoutError:
            try:
                process.kill()
            except Exception:
                pass

    @staticmethod
    async def _check_port(host: str, port: int) -> bool:
        """检查端口是否开放。"""
        import asyncio
        try:
            _, writer = await asyncio.open_connection(host, port)
            writer.close()
            await writer.wait_closed()
            return True
        except (OSError, ConnectionError):
            return False

    async def _enrich(self, text: str, session_id: str) -> str:
        """上下文增强（如果记忆系统可用）。"""
        if self._memory is None:
            return text
        try:
            return await enrich_message_with_context(
                self._memory,
                session_id,
                text,
                token_budget=self._config.context_token_budget,
            )
        except Exception as e:
            logger.debug("上下文增强失败，使用原文: %s", e)
            return text

    async def _try_evomap_hub(self, feedback: str) -> str | None:
        """查询 EvoMap Hub 是否有资产能处理用户请求。

        当 LLM 和 OpenHuman 都无法处理时，作为最后回退方案。
        通过 GEP-A2A 协议搜索 Hub 中的 Gene/Capsule 资产。
        """
        try:
            from inputmethod.agent.evomap_hub import query_evomap_for_task
        except ImportError as e:
            logger.debug("EvoMap Hub 模块不可用: %s", e)
            return None

        try:
            result = await query_evomap_for_task(feedback, timeout=15.0)
            if result:
                logger.info("EvoMap Hub 资产结果: %s", result[:100])
                return result
        except Exception as e:
            logger.warning("EvoMap Hub 查询失败: %s", e)

        return None


# LLM/Agent 自述无法处理的关键词
_CANNOT_MARKERS = (
    "无法", "不能", "不可以", "没能力", "没有能力",
    "无法访问", "无法直接", "无法执行", "无法读取", "无法查看",
    "我目前只能", "我只能", "暂不支持", "不支持",
    "can't", "cannot", "unable", "i can only", "i could only",
    "not able to", "don't have access",
)


def _llm_says_cannot(text: str) -> bool:
    """检测 LLM 回复是否自述无法处理。

    通过关键词匹配判断 LLM 是否表示无法完成用户请求。
    即使工具调用没有失败，LLM 也可能在文本中说明自己无法处理。
    """
    if not text:
        return False
    text_lower = text.lower()
    for marker in _CANNOT_MARKERS:
        if marker.lower() in text_lower:
            return True
    return False


def _agent_says_cannot(text: str) -> bool:
    """检测 Agent（OpenHuman）回复是否自述无法处理。"""
    return _llm_says_cannot(text)

