"""Agent 操作模块 — 检测并执行文本中的指令意图。

支持的操作：搜索、翻译、计算。所有操作通过调用 LLM 完成。

依赖:
    evomap.adapters.llm_adapter.LLMAdapter
"""
from __future__ import annotations

import logging
import re

from evomap.adapters.llm_adapter import LLMAdapter, LLMError

logger = logging.getLogger(__name__)


# 意图关键词模式：每种操作对应一组正则
_INTENT_PATTERNS: dict[str, list[str]] = {
    "搜索": [
        r"搜索",
        r"搜一下",
        r"查找",
        r"查询",
        r"search\s+for",
        r"google",
    ],
    "翻译": [
        r"翻译",
        r"译为",
        r"译成",
        r"translate",
    ],
    "计算": [
        r"计算",
        r"算一下",
        r"等于多少",
        r"calculate",
        r"compute",
    ],
}

# 操作执行 prompt 模板
_OP_PROMPT = """用户发出了一个{op_type}指令，请执行并返回结果。

指令内容：{op_text}

请直接返回执行结果，不要包含额外解释。"""


class AgentOps:
    """Agent 操作处理器 — 检测指令意图并调用 LLM 执行。

    调用示例::

        ops = AgentOps(llm)
        op_type = ops.detect_intent("帮我搜索一下天气")
        if op_type:
            result = await ops.execute("帮我搜索一下天气")
    """

    def __init__(self, llm: LLMAdapter):
        self._llm = llm

    def detect_intent(self, text: str) -> str | None:
        """检测文本是否包含指令意图。

        Args:
            text: 待检测的文本。

        Returns:
            操作类型（"搜索"/"翻译"/"计算"），无意图时返回 None。
        """
        if not text:
            return None
        for op_type, patterns in _INTENT_PATTERNS.items():
            for pattern in patterns:
                if re.search(pattern, text, re.IGNORECASE):
                    return op_type
        return None

    async def execute(self, op_text: str) -> str:
        """异步执行操作，返回结果文本。

        先通过 detect_intent 识别意图，再调用 LLM 执行。
        如果无法识别意图或执行失败，返回空字符串。

        Args:
            op_text: 操作指令文本。

        Returns:
            LLM 执行结果文本。
        """
        op_type = self.detect_intent(op_text)
        if op_type is None:
            logger.debug("未检测到操作意图: %s", op_text)
            return ""

        prompt = _OP_PROMPT.format(op_type=op_type, op_text=op_text)
        try:
            reply = await self._llm.chat_single(prompt, temperature=0.3)
            return reply.strip() if reply else ""
        except LLMError as e:
            logger.error("操作执行失败: op_type=%s error=%s", op_type, e)
            return ""
        except Exception:
            logger.exception("操作执行异常: op_type=%s", op_type)
            return ""
