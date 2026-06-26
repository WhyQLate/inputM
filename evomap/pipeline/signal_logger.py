"""用户行为信号记录器 — 记录用户行为供 Evolver 进化。

记录的信号类型：
    candidate_selected   — 用户选择了哪个候选（原话/人格补正/操作）
    candidate_cancelled  — 用户取消候选选择
    feedback_submitted   — 用户提交意见反馈
    route_decision       — 路由决策（llm/openhuman）+ 延时 + 回退原因
    openhuman_reply      — OpenHuman 回复结果（成功/失败/延时）

信号写入 data/memory/user_signals.jsonl，Evolver 通过 MEMORY_DIR 读取，
分析用户偏好和行为模式，产生进化 Gene（prompt_update/behavior_tuning）。

进化闭环：
    用户行为 → 信号记录 → Evolver 分析 → 产生 Gene
    → EvolutionConsumer 消费 → 通过 RPC 应用到 OpenHuman
    → OpenHuman 行为改变 → 用户行为（闭环）

隐私模式：
    当 InputMethodConfig.privacy_mode 为 True 时，所有 log_* 调用直接返回，
    不写入信号文件。用于"临时对话"场景下保护用户隐私。
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path

logger = logging.getLogger(__name__)

# 信号文件路径
_SIGNALS_FILE = Path("data/memory/user_signals.jsonl")

# 进程内隐私模式开关（由 UI 切换，覆盖 InputMethodConfig 的设置）
# True 时所有 log_* 调用静默返回
_privacy_mode: bool = False


def set_privacy_mode(enabled: bool) -> None:
    """设置进程内隐私模式开关。

    Args:
        enabled: True 启用（不记录信号），False 关闭（正常记录）。
    """
    global _privacy_mode
    _privacy_mode = enabled
    logger.info("信号记录隐私模式: %s", "启用（不记录）" if enabled else "关闭")


def is_privacy_mode() -> bool:
    """查询当前隐私模式状态。"""
    return _privacy_mode


def log_signal(signal_type: str, **data) -> None:
    """记录一条用户行为信号。

    Args:
        signal_type: 信号类型（candidate_selected/feedback_submitted/...）
        **data: 信号数据（任意键值对）

    示例::

        log_signal("candidate_selected",
            label="人格补正",
            original="你好",
            selected="你好喵~",
            session_id="session_abc",
        )
    """
    if _privacy_mode:
        logger.debug("隐私模式启用，跳过信号记录: %s", signal_type)
        return
    try:
        _SIGNALS_FILE.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "type": signal_type,
            **data,
        }
        with open(_SIGNALS_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception as e:
        logger.debug("信号记录失败: %s", e)


def log_candidate_selected(
    label: str,
    original: str,
    selected: str,
    session_id: str,
) -> None:
    """记录用户选择了某个候选。

    Args:
        label: 候选标签（原话/人格补正/意见/操作）
        original: STT 识别原话
        selected: 用户选择的文本
        session_id: 会话 ID
    """
    log_signal(
        "candidate_selected",
        label=label,
        original=original[:100],
        selected=selected[:100],
        is_persona_accepted=(label == "人格补正"),
        session_id=session_id,
    )


def log_candidate_cancelled(session_id: str) -> None:
    """记录用户取消了候选选择。"""
    log_signal(
        "candidate_cancelled",
        session_id=session_id,
    )


def log_feedback_submitted(
    feedback: str,
    original: str,
    correction: str,
    session_id: str,
) -> None:
    """记录用户提交了意见反馈。

    Args:
        feedback: 用户的意见反馈文本
        original: STT 识别原话
        correction: 之前的补正结果
        session_id: 会话 ID
    """
    log_signal(
        "feedback_submitted",
        feedback=feedback[:200],
        original=original[:100],
        correction=correction[:100],
        session_id=session_id,
    )


def log_route_decision(
    message: str,
    route: str,
    elapsed: float,
    fallback_reason: str,
    session_id: str,
) -> None:
    """记录路由决策。

    Args:
        message: 用户消息（预览）
        route: 路由选择（llm/openhuman）
        elapsed: 延时（秒）
        fallback_reason: 回退原因（如果有）
        session_id: 会话 ID
    """
    log_signal(
        "route_decision",
        message_preview=message[:100],
        route=route,
        elapsed=round(elapsed, 2),
        fallback_reason=fallback_reason,
        is_fast=(elapsed < 10.0),
        session_id=session_id,
    )


def log_openhuman_reply(
    message: str,
    reply: str,
    elapsed: float,
    success: bool,
    error_type: str = "",
    session_id: str = "",
) -> None:
    """记录 OpenHuman 回复结果。

    Args:
        message: 用户消息（预览）
        reply: OpenHuman 回复（预览）
        elapsed: 延时（秒）
        success: 是否成功
        error_type: 错误类型（如果失败）
        session_id: 会话 ID
    """
    log_signal(
        "openhuman_reply",
        message_preview=message[:100],
        reply_preview=reply[:100] if success else "",
        elapsed=round(elapsed, 2),
        success=success,
        error_type=error_type,
        is_fast=(elapsed < 10.0),
        session_id=session_id,
    )


def get_signal_stats() -> dict:
    """获取信号统计摘要（供调试和进化分析）。

    Returns:
        各信号类型的计数和关键指标。
    """
    if not _SIGNALS_FILE.exists():
        return {"total": 0}

    stats = {
        "total": 0,
        "candidate_selected": 0,
        "persona_accepted": 0,
        "feedback_submitted": 0,
        "route_decision": 0,
        "openhuman_reply": 0,
        "openhuman_success": 0,
        "openhuman_fast": 0,
        "avg_openhuman_elapsed": 0.0,
    }
    elapsed_sum = 0.0
    elapsed_count = 0

    try:
        with open(_SIGNALS_FILE, "r", encoding="utf-8") as f:
            for line in f:
                try:
                    entry = json.loads(line)
                    stats["total"] += 1
                    t = entry.get("type", "")
                    if t == "candidate_selected":
                        stats["candidate_selected"] += 1
                        if entry.get("is_persona_accepted"):
                            stats["persona_accepted"] += 1
                    elif t == "feedback_submitted":
                        stats["feedback_submitted"] += 1
                    elif t == "route_decision":
                        stats["route_decision"] += 1
                    elif t == "openhuman_reply":
                        stats["openhuman_reply"] += 1
                        if entry.get("success"):
                            stats["openhuman_success"] += 1
                        if entry.get("is_fast"):
                            stats["openhuman_fast"] += 1
                        elapsed_sum += entry.get("elapsed", 0)
                        elapsed_count += 1
                except Exception:
                    pass
    except Exception as e:
        logger.debug("读取信号统计失败: %s", e)

    if elapsed_count > 0:
        stats["avg_openhuman_elapsed"] = round(elapsed_sum / elapsed_count, 2)

    return stats
