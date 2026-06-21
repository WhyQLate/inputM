"""LLM 工具定义 — 为输入法 Agent 提供 function calling 能力。

当 OpenHuman 不可用时，LLM 可通过这些工具获取外部信息，
如当前日期/节日、网络搜索等。

工具定义遵循 OpenAI function calling 格式，
通过 LLMAdapter.chat_with_tools() 使用。
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Callable

logger = logging.getLogger(__name__)


# ── 工具定义（OpenAI function calling 格式） ──

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "get_current_date",
            "description": (
                "获取当前日期、星期和节日信息。"
                "当用户提到节日、日期相关话题时调用此工具。"
            ),
            "parameters": {
                "type": "object",
                "properties": {},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": (
                "搜索网络获取实时信息。"
                "当需要查询最新资讯、天气、新闻等外部信息时调用。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "搜索关键词",
                    },
                },
                "required": ["query"],
            },
        },
    },
]


# ── 节日数据 ──

# 公历固定节日 (month, day) → 节日名
_FIXED_FESTIVALS: dict[tuple[int, int], str] = {
    (1, 1): "元旦",
    (2, 14): "情人节",
    (3, 8): "妇女节",
    (3, 12): "植树节",
    (4, 1): "愚人节",
    (5, 1): "劳动节",
    (5, 4): "青年节",
    (6, 1): "儿童节",
    (7, 1): "建党节",
    (8, 1): "建军节",
    (9, 10): "教师节",
    (10, 1): "国庆节",
    (12, 25): "圣诞节",
    (12, 24): "平安夜",
}

# 农历节日（近似日期，实际需农历计算，此处用常见日期范围提示）
_LUNAR_FESTIVALS_NOTE = "农历节日（春节、元宵、端午、中秋等）需根据农历日期判断"


# ── 工具执行函数 ──

def _get_current_date() -> str:
    """获取当前日期和节日信息。"""
    now = datetime.now()
    month, day = now.month, now.day
    weekday_names = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"]
    weekday = weekday_names[now.weekday()]

    festivals = []
    if (month, day) in _FIXED_FESTIVALS:
        festivals.append(_FIXED_FESTIVALS[(month, day)])

    # 端午节（农历五月初五）通常在公历 5 月底到 6 月下旬
    # 这里简单提示
    if month == 6 and 15 <= day <= 25:
        festivals.append("可能是端午节（需确认农历日期）")
    # 中秋节（农历八月十五）通常在公历 9 月到 10 月初
    if month == 9 and 10 <= day <= 30:
        festivals.append("可能是中秋节（需确认农历日期）")
    # 春节（农历正月初一）通常在公历 1 月下旬到 2 月中旬
    if (month == 1 and day >= 20) or (month == 2 and day <= 15):
        festivals.append("可能是春节（需确认农历日期）")

    festival_str = f"，节日: {', '.join(festivals)}" if festivals else ""
    return (
        f"当前日期: {now.strftime('%Y年%m月%d日')}，{weekday}"
        f"{festival_str}"
    )


def _web_search(query: str) -> str:
    """网络搜索（简化版：返回提示，实际搜索需要外部 API）。"""
    # TODO: 可接入搜索 API（如 Bing、Google Custom Search）
    # 当前返回提示，让 LLM 知道搜索功能暂不可用
    return f"网络搜索功能暂未配置。搜索关键词: {query}。请基于已有知识回答。"


def execute_tool(name: str, args: dict[str, Any]) -> str:
    """执行工具调用，返回结果字符串。

    Args:
        name: 工具名称。
        args: 工具参数（已从 JSON 解析）。

    Returns:
        工具执行结果文本。
    """
    if name == "get_current_date":
        return _get_current_date()
    elif name == "web_search":
        return _web_search(args.get("query", ""))
    else:
        return f"未知工具: {name}"


def get_tool_executor() -> Callable[[str, dict[str, Any]], str]:
    """返回工具执行函数（供 LLMAdapter.chat_with_tools 使用）。"""
    return execute_tool
