"""Evolver 信号桥接层 — 将用户行为信号转换为 Evolver 可读的 memory_graph.jsonl。

Evolver 期望的信号格式（memory_graph.jsonl）：
    {
        "timestamp": "ISO 字符串",
        "gene_id": "ad_hoc",
        "signals": ["signal1", "signal2"],
        "outcome": {"status": "success|failed", "score": 0.8, "note": "summary"},
        "cwd": "/path/to/project",
        "source": "inputmethod:signal_bridge"
    }

桥接逻辑：
    candidate_selected + is_persona_accepted=True  → persona_accepted
    candidate_selected + is_persona_accepted=False → persona_rejected
    feedback_submitted                              → user_improvement_suggestion
    route_decision + fallback_reason                → route_misjudgment
    openhuman_reply + success=False                 → agent_failure
    openhuman_reply + elapsed>10                    → perf_bottleneck
    openhuman_reply + success=True + elapsed<5      → stable_success_plateau

调用方式：
    from evomap.pipeline.signal_bridge import SignalBridge
    bridge = SignalBridge()
    bridge.sync()  # 将 user_signals.jsonl 转换为 memory_graph.jsonl
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)

# 输入：用户行为信号文件
_USER_SIGNALS_FILE = Path("data/memory/user_signals.jsonl")

# 输出：Evolver memory_graph.jsonl（位于 MEMORY_DIR/evolution/ 下）
def _get_memory_graph_path() -> Path:
    """获取 memory_graph.jsonl 路径。

    优先级：
    1. MEMORY_GRAPH_PATH 环境变量
    2. MEMORY_DIR/evolution/memory_graph.jsonl
    3. data/memory/evolution/memory_graph.jsonl（默认）
    """
    env_path = os.environ.get("MEMORY_GRAPH_PATH")
    if env_path:
        return Path(env_path)

    memory_dir = os.environ.get("MEMORY_DIR", "data/memory")
    return Path(memory_dir) / "evolution" / "memory_graph.jsonl"


# 已同步的信号唯一键集合（避免重复写入）
_synced_keys: set[str] = set()


class SignalBridge:
    """用户行为信号 → Evolver memory_graph.jsonl 桥接器。"""

    def __init__(self):
        self._user_signals_file = _USER_SIGNALS_FILE
        self._memory_graph_path = _get_memory_graph_path()
        self._load_synced_keys()

    def _load_synced_keys(self) -> None:
        """加载已同步的唯一键，避免重复写入。"""
        try:
            if self._memory_graph_path.exists():
                with open(self._memory_graph_path, "r", encoding="utf-8") as f:
                    for line in f:
                        try:
                            entry = json.loads(line)
                            if entry.get("source") == "inputmethod:signal_bridge":
                                # 用 timestamp + signals + note 作为唯一键
                                key = self._make_key(entry)
                                if key:
                                    _synced_keys.add(key)
                        except Exception:
                            pass
        except Exception as e:
            logger.debug("加载已同步键失败: %s", e)

    @staticmethod
    def _make_key(entry: dict) -> str:
        """生成唯一键：timestamp + signals + note 摘要。"""
        ts = entry.get("timestamp", "")
        signals = ",".join(entry.get("signals", []))
        note = entry.get("outcome", {}).get("note", "")[:50]
        return f"{ts}|{signals}|{note}"

    def sync(self) -> dict:
        """将 user_signals.jsonl 转换为 memory_graph.jsonl 格式。

        Returns:
            同步统计: {"synced": N, "skipped": N, "errors": N}
        """
        if not self._user_signals_file.exists():
            return {"synced": 0, "skipped": 0, "errors": 0}

        stats = {"synced": 0, "skipped": 0, "errors": 0}
        entries_to_write: list[str] = []

        try:
            with open(self._user_signals_file, "r", encoding="utf-8") as f:
                for line in f:
                    try:
                        signal = json.loads(line)
                        ts = signal.get("timestamp", "")

                        # 转换为 Evolver 格式
                        entry = self._convert_signal(signal)
                        if entry:
                            key = self._make_key(entry)
                            if key in _synced_keys:
                                stats["skipped"] += 1
                                continue

                            entries_to_write.append(
                                json.dumps(entry, ensure_ascii=False)
                            )
                            _synced_keys.add(key)
                            stats["synced"] += 1
                    except Exception as e:
                        logger.debug("转换信号失败: %s", e)
                        stats["errors"] += 1
        except Exception as e:
            logger.warning("读取用户信号失败: %s", e)
            return stats

        # 追加写入 memory_graph.jsonl
        if entries_to_write:
            try:
                self._memory_graph_path.parent.mkdir(parents=True, exist_ok=True)
                with open(self._memory_graph_path, "a", encoding="utf-8") as f:
                    for entry_str in entries_to_write:
                        f.write(entry_str + "\n")
                logger.info(
                    "信号桥接: %d 条信号已同步到 %s",
                    len(entries_to_write),
                    self._memory_graph_path,
                )
            except Exception as e:
                logger.warning("写入 memory_graph.jsonl 失败: %s", e)
                stats["synced"] = 0
                stats["errors"] += len(entries_to_write)

        return stats

    def _convert_signal(self, signal: dict) -> dict | None:
        """将用户行为信号转换为 Evolver memory_graph 条目。

        Args:
            signal: 用户行为信号（来自 user_signals.jsonl）

        Returns:
            Evolver memory_graph 条目，或 None（如果信号不可转换）
        """
        signal_type = signal.get("type", "")
        ts = signal.get("timestamp", "")
        session_id = signal.get("session_id", "")

        if signal_type == "candidate_selected":
            return self._convert_candidate_selected(signal, ts, session_id)
        elif signal_type == "candidate_cancelled":
            return self._convert_candidate_cancelled(signal, ts, session_id)
        elif signal_type == "feedback_submitted":
            return self._convert_feedback(signal, ts, session_id)
        elif signal_type == "route_decision":
            return self._convert_route_decision(signal, ts, session_id)
        elif signal_type == "openhuman_reply":
            return self._convert_openhuman_reply(signal, ts, session_id)
        else:
            return None

    def _convert_candidate_selected(
        self, signal: dict, ts: str, session_id: str
    ) -> dict:
        """转换候选选择信号。"""
        is_accepted = signal.get("is_persona_accepted", False)
        label = signal.get("label", "")
        original = signal.get("original", "")[:50]
        selected = signal.get("selected", "")[:50]

        if is_accepted:
            signals = ["persona_accepted"]
            outcome = {
                "status": "success",
                "score": 0.8,
                "note": f"用户接受了人格补正: {original} → {selected}",
            }
        else:
            signals = ["persona_rejected"]
            outcome = {
                "status": "failed",
                "score": 0.3,
                "note": f"用户选择了原话而非补正: {original}",
            }

        return self._make_entry(ts, signals, outcome, session_id)

    def _convert_candidate_cancelled(
        self, signal: dict, ts: str, session_id: str
    ) -> dict:
        """转换候选取消信号。"""
        return self._make_entry(
            ts,
            ["persona_rejected"],
            {"status": "failed", "score": 0.2, "note": "用户取消了候选选择"},
            session_id,
        )

    def _convert_feedback(
        self, signal: dict, ts: str, session_id: str
    ) -> dict:
        """转换意见反馈信号。"""
        feedback = signal.get("feedback", "")[:100]
        return self._make_entry(
            ts,
            ["user_improvement_suggestion"],
            {
                "status": "success",
                "score": 0.7,
                "note": f"用户意见反馈: {feedback}",
            },
            session_id,
        )

    def _convert_route_decision(
        self, signal: dict, ts: str, session_id: str
    ) -> dict:
        """转换路由决策信号。"""
        route = signal.get("route", "")
        elapsed = signal.get("elapsed", 0)
        fallback_reason = signal.get("fallback_reason", "")

        if fallback_reason:
            signals = ["route_misjudgment"]
            outcome = {
                "status": "failed",
                "score": 0.3,
                "note": f"路由到 {route} 失败: {fallback_reason} ({elapsed}s)",
            }
        elif elapsed > 10:
            signals = ["perf_bottleneck"]
            outcome = {
                "status": "success",
                "score": 0.5,
                "note": f"路由到 {route} 成功但慢: {elapsed}s",
            }
        else:
            signals = ["stable_success_plateau"]
            outcome = {
                "status": "success",
                "score": 0.8,
                "note": f"路由到 {route} 快速成功: {elapsed}s",
            }

        return self._make_entry(ts, signals, outcome, session_id)

    def _convert_openhuman_reply(
        self, signal: dict, ts: str, session_id: str
    ) -> dict:
        """转换 OpenHuman 回复信号。"""
        success = signal.get("success", False)
        elapsed = signal.get("elapsed", 0)
        error_type = signal.get("error_type", "")

        if not success:
            signals = ["agent_failure"]
            if "subagent" in error_type:
                signals.append("subagent_delegation_blocked")
            outcome = {
                "status": "failed",
                "score": 0.2,
                "note": f"OpenHuman 失败: {error_type} ({elapsed}s)",
            }
        elif elapsed > 10:
            signals = ["perf_bottleneck"]
            outcome = {
                "status": "success",
                "score": 0.5,
                "note": f"OpenHuman 慢: {elapsed}s",
            }
        else:
            signals = ["stable_success_plateau"]
            outcome = {
                "status": "success",
                "score": 0.9,
                "note": f"OpenHuman 快速成功: {elapsed}s",
            }

        return self._make_entry(ts, signals, outcome, session_id)

    @staticmethod
    def _make_entry(
        timestamp: str,
        signals: list[str],
        outcome: dict,
        session_id: str,
    ) -> dict:
        """构建 Evolver memory_graph 条目。"""
        return {
            "timestamp": timestamp,
            "gene_id": "inputmethod_signal",
            "signals": signals,
            "outcome": outcome,
            "cwd": str(Path.cwd()),
            "source": "inputmethod:signal_bridge",
            "session_id": session_id,
        }
