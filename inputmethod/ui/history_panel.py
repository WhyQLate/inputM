"""历史记录面板 — 展示对话/信号/进化产物。

基于 PyQt6 的独立窗口，通过 CLI `/history` 命令或托盘菜单触发。

三个标签页：
    - 对话历史：展示 memory/sessions 和 memory/archives 中的对话记录
    - 用户信号：展示 user_signals.jsonl 中的行为信号，按类型分组
    - 进化产物：展示 route_keywords.json、persona_overrides 等进化结果

风格与 cli_terminal.py 一致：黑底绿字、等宽字体。
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QFont
from PyQt6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QPushButton,
    QTextEdit,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

logger = logging.getLogger(__name__)


# 终端风格样式表（与 cli_terminal.py 保持一致）
_STYLESHEET = """
QWidget#HistoryPanelRoot {
    background-color: #000000;
}
QTabWidget::pane {
    border: 1px solid #1a1a1a;
    background-color: #000000;
}
QTabBar::tab {
    background-color: #000000;
    color: #00aa00;
    border: 1px solid #1a1a1a;
    padding: 6px 14px;
    font-family: Consolas, "Courier New", monospace;
    font-size: 13px;
}
QTabBar::tab:selected {
    background-color: #00ff00;
    color: #000000;
}
QTextEdit {
    background-color: #000000;
    color: #00ff00;
    border: 1px solid #1a1a1a;
    font-family: Consolas, "Courier New", monospace;
    font-size: 13px;
}
QPushButton {
    background-color: #000000;
    color: #00ff00;
    border: 1px solid #00ff00;
    padding: 4px 12px;
    font-family: Consolas, "Courier New", monospace;
    font-size: 13px;
}
QPushButton:hover {
    background-color: #00ff00;
    color: #000000;
}
QLabel#StatusLabel {
    color: #00aa00;
    font-family: Consolas, "Courier New", monospace;
    font-size: 12px;
}
"""


def _read_jsonl(file_path: Path) -> list[dict]:
    """读取会话文件。

    file_memory 以单个 JSON 数组形式保存会话（{session_id}.json），
    非早期的 JSON Lines 格式，故按整体 JSON 解析。
    """
    if not file_path.exists():
        return []
    try:
        data = json.loads(file_path.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return [m for m in data if isinstance(m, dict)]
    except Exception:
        pass
    return []


def _read_json(file_path: Path):
    if not file_path.exists():
        return None
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


class HistoryPanel(QWidget):
    """历史记录面板 — 三标签页展示对话/信号/进化产物。

    用法::

        panel = HistoryPanel(memory_path, parent)
        panel.show()
        panel.refresh()  # 重新加载数据
    """

    def __init__(self, memory_path: str | Path, parent: QWidget | None = None):
        super().__init__(parent)
        self._memory_path = Path(memory_path)
        self._build_ui()
        self.refresh()

    def _build_ui(self) -> None:
        self.setObjectName("HistoryPanelRoot")
        self.setWindowTitle("AI 输入法 · 历史记录")
        self.resize(720, 520)
        self.setStyleSheet(_STYLESHEET)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        # 顶部状态栏
        top_bar = QHBoxLayout()
        self._status_label = QLabel("就绪")
        self._status_label.setObjectName("StatusLabel")
        top_bar.addWidget(self._status_label)
        top_bar.addStretch()
        refresh_btn = QPushButton("刷新")
        refresh_btn.clicked.connect(self.refresh)
        top_bar.addWidget(refresh_btn)
        export_btn = QPushButton("导出全部")
        export_btn.clicked.connect(self._on_export_all)
        top_bar.addWidget(export_btn)
        close_btn = QPushButton("关闭")
        close_btn.clicked.connect(self.close)
        top_bar.addWidget(close_btn)
        layout.addLayout(top_bar)

        # 标签页
        self._tabs = QTabWidget()
        self._memory_view = QTextEdit()
        self._memory_view.setReadOnly(True)
        self._signals_view = QTextEdit()
        self._signals_view.setReadOnly(True)
        self._genes_view = QTextEdit()
        self._genes_view.setReadOnly(True)
        self._tabs.addTab(self._memory_view, "对话历史")
        self._tabs.addTab(self._signals_view, "用户信号")
        self._tabs.addTab(self._genes_view, "进化产物")
        layout.addWidget(self._tabs)

    def refresh(self) -> None:
        """重新加载所有数据并刷新显示。"""
        try:
            self._load_memory()
            self._load_signals()
            self._load_genes()
            self._status_label.setText(
                f"已刷新: {self._memory_path} · {self._timestamp()}"
            )
        except Exception as e:
            self._status_label.setText(f"刷新失败: {e}")
            logger.exception("历史面板刷新失败: %s", e)

    @staticmethod
    def _timestamp() -> str:
        import time
        return time.strftime("%H:%M:%S")

    def _load_memory(self) -> None:
        """加载并渲染对话历史。"""
        lines: list[str] = []
        sessions_dir = self._memory_path / "sessions"
        archives_dir = self._memory_path / "archives"

        # 活跃会话
        if sessions_dir.exists():
            session_files = sorted(sessions_dir.glob("*.json"))
            lines.append(f"=== 活跃会话（{len(session_files)} 个）===")
            lines.append("")
            for f in session_files:
                messages = _read_jsonl(f)
                lines.append(f"--- {f.stem}（{len(messages)} 条消息）---")
                for msg in messages[-30:]:  # 仅显示最近 30 条
                    role = msg.get("role", "?")
                    content = (msg.get("content", "") or "")[:200]
                    ts = msg.get("timestamp", "")
                    lines.append(f"  [{ts}] {role}: {content}")
                lines.append("")

        # 归档会话
        if archives_dir.exists():
            archive_files = sorted(archives_dir.glob("*.json"))
            lines.append(f"=== 已归档会话（{len(archive_files)} 个）===")
            lines.append("")
            for f in archive_files[:5]:  # 仅显示前 5 个归档
                messages = _read_jsonl(f)
                lines.append(f"--- {f.stem}（{len(messages)} 条消息，仅显示前 10 条）---")
                for msg in messages[:10]:
                    role = msg.get("role", "?")
                    content = (msg.get("content", "") or "")[:200]
                    lines.append(f"  {role}: {content}")
                lines.append("")

        if not lines:
            lines.append("(暂无对话历史)")

        self._memory_view.setPlainText("\n".join(lines))

    def _load_signals(self) -> None:
        """加载并渲染用户行为信号。"""
        lines: list[str] = []
        signals_file = self._memory_path / "user_signals.jsonl"
        route_file = self._memory_path / "route_log.jsonl"

        # 用户信号
        signals = _read_jsonl(signals_file)
        lines.append(f"=== 用户行为信号（共 {len(signals)} 条）===")
        if signals:
            # 按类型统计
            type_counts: dict[str, int] = {}
            for s in signals:
                t = s.get("type", "unknown")
                type_counts[t] = type_counts.get(t, 0) + 1
            lines.append("")
            lines.append("--- 类型统计 ---")
            for t, c in sorted(type_counts.items(), key=lambda x: -x[1]):
                lines.append(f"  {t}: {c}")
            lines.append("")
            lines.append("--- 最近 30 条 ---")
            for s in signals[-30:]:
                ts = s.get("timestamp", "")
                t = s.get("type", "")
                preview = {k: v for k, v in s.items()
                           if k not in ("timestamp", "type") and v}
                lines.append(f"  [{ts}] {t}: {json.dumps(preview, ensure_ascii=False)[:100]}")
        else:
            lines.append("(暂无信号)")
        lines.append("")

        # 路由日志
        routes = _read_jsonl(route_file)
        lines.append(f"=== 路由决策日志（共 {len(routes)} 条）===")
        if routes:
            lines.append("")
            lines.append("--- 最近 20 条 ---")
            for r in routes[-20:]:
                ts = r.get("timestamp", "")
                msg = (r.get("message_preview", "") or "")[:40]
                route = r.get("route", "?")
                elapsed = r.get("elapsed", 0)
                fallback = r.get("fallback_reason", "")
                line = f"  [{ts}] {route} ({elapsed}s) msg={msg}"
                if fallback:
                    line += f" fallback={fallback}"
                lines.append(line)
        else:
            lines.append("(暂无路由日志)")

        self._signals_view.setPlainText("\n".join(lines))

    def _load_genes(self) -> None:
        """加载并渲染进化产物。"""
        lines: list[str] = []

        # 路由进化关键词
        rk = _read_json(self._memory_path / "route_keywords.json")
        lines.append("=== 路由进化关键词 ===")
        if rk:
            lines.append("```json")
            lines.append(json.dumps(rk, ensure_ascii=False, indent=2))
            lines.append("```")
        else:
            lines.append("(暂无路由进化数据)")
        lines.append("")

        # 人格进化覆盖
        po = _read_json(self._memory_path / "persona_overrides.json")
        lines.append("=== 人格进化覆盖 ===")
        if po:
            lines.append("```json")
            lines.append(json.dumps(po, ensure_ascii=False, indent=2))
            lines.append("```")
        else:
            lines.append("(暂无人格进化数据)")
        lines.append("")

        # 进化历史
        eh = _read_jsonl(self._memory_path / "evolution_history.jsonl")
        lines.append(f"=== 进化历史（共 {len(eh)} 条）===")
        if eh:
            lines.append("")
            for e in eh[-20:]:
                ts = e.get("timestamp", "")
                t = e.get("type", "")
                lines.append(f"  [{ts}] {t}: {json.dumps(e, ensure_ascii=False)[:150]}")
        else:
            lines.append("(暂无进化历史)")

        self._genes_view.setPlainText("\n".join(lines))

    def _on_export_all(self) -> None:
        """导出全部数据为 Markdown。"""
        try:
            from inputmethod.tools.data_exporter import export_all
            output_path = export_all(
                fmt="markdown",
                data_type="all",
                memory_path=str(self._memory_path),
            )
            self._status_label.setText(f"已导出: {output_path}")
        except Exception as e:
            self._status_label.setText(f"导出失败: {e}")
            logger.exception("历史面板导出失败: %s", e)
