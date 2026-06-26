"""CLI 终端窗口 — 终端风格的多轮对话界面。

基于 PyQt6 的 QWidget，提供：
    - 上方：对话历史显示区（QTextEdit，只读，黑底绿字终端风格）
    - 下方：输入框（QLineEdit）+ 发送按钮 + 填入按钮
    - 回车发送消息，触发 `message_sent` 信号
    - `append_message(role, text)` 追加消息到对话区
    - `fill_clicked` 信号用于将最后一条助手回复填入焦点窗口
    - `get_last_reply()` 返回最后一条助手回复
    - 窗口大小 600x400，可调整

终端风格：黑色背景、绿色等宽字体。
"""
from __future__ import annotations

import logging
from typing import Literal

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QFont, QKeyEvent, QTextCursor
from PyQt6.QtWidgets import (
    QHBoxLayout,
    QLineEdit,
    QPushButton,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

logger = logging.getLogger(__name__)

# 角色类型：用户 / 助手 / 系统
Role = Literal["user", "assistant", "system"]

# 终端风格样式表：黑底绿字
_STYLESHEET = """
QWidget#CLITerminalRoot {
    background-color: #000000;
}
QTextEdit#HistoryView {
    background-color: #000000;
    color: #00ff00;
    border: 1px solid #1a1a1a;
    font-family: Consolas, "Courier New", monospace;
    font-size: 13px;
}
QLineEdit#InputBox {
    background-color: #000000;
    color: #00ff00;
    border: 1px solid #1a1a1a;
    font-family: Consolas, "Courier New", monospace;
    font-size: 13px;
    padding: 4px;
}
QLineEdit#InputBox:focus {
    border: 1px solid #00ff00;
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
QPushButton:pressed {
    background-color: #00cc00;
    color: #000000;
}
"""

# 角色前缀映射：终端风格提示符
_ROLE_PREFIX: dict[str, str] = {
    "user": "user> ",
    "assistant": "ai> ",
    "system": "sys> ",
}

# 角色对应的 HTML 颜色（用于在 QTextEdit 中区分角色）
_ROLE_COLOR: dict[str, str] = {
    "user": "#ffffff",  # 用户消息白色
    "assistant": "#00ff00",  # 助手消息绿色
    "system": "#ffff00",  # 系统消息黄色
}


def _escape_html(text: str) -> str:
    """转义 HTML 特殊字符，避免消息内容破坏富文本渲染。"""
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


class _InputBox(QLineEdit):
    """终端风格输入框 — 回车发送，Shift+Enter 不触发（保留换行扩展空间）。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("InputBox")
        self.setPlaceholderText("输入消息后按回车发送...")


class CLITerminal(QWidget):
    """CLI 终端风格多轮对话窗口。

    信号：
        message_sent(str): 用户发送消息，参数为消息文本。
        fill_clicked(): 用户点击"填入"按钮，请求将最后一条助手回复
            填入外部焦点窗口。

    使用示例::

        term = CLITerminal()
        term.message_sent.connect(lambda text: agent.send(text))
        term.fill_clicked.connect(lambda: injector.inject(term.get_last_reply()))
        term.append_message("user", "你好")
        term.append_message("assistant", "你好，有什么可以帮你的？")
        term.show()
    """

    message_sent = pyqtSignal(str)
    fill_clicked = pyqtSignal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("CLITerminalRoot")
        self.setWindowTitle("CLI 终端")
        self.resize(600, 400)
        self.setMinimumSize(400, 300)

        self.setStyleSheet(_STYLESHEET)

        # 对话历史：[(role, text), ...]，用于 get_last_reply 查询
        self._history: list[tuple[str, str]] = []

        self._build_ui()

    def _build_ui(self) -> None:
        """构建界面：上方对话历史，下方输入区。"""
        root_layout = QVBoxLayout(self)
        root_layout.setContentsMargins(6, 6, 6, 6)
        root_layout.setSpacing(6)

        # 对话历史显示区
        self._history_view = QTextEdit()
        self._history_view.setObjectName("HistoryView")
        self._history_view.setReadOnly(True)
        # 等宽字体兜底（部分系统无 Consolas）
        font = QFont("Consolas", 10)
        font.setStyleHint(QFont.StyleHint.Monospace)
        self._history_view.setFont(font)
        root_layout.addWidget(self._history_view, 1)

        # 输入区：输入框 + 发送按钮 + 填入按钮
        input_layout = QHBoxLayout()
        input_layout.setContentsMargins(0, 0, 0, 0)
        input_layout.setSpacing(6)

        self._input_box = _InputBox(self)
        self._input_box.returnPressed.connect(self._on_send_clicked)
        input_layout.addWidget(self._input_box, 1)

        self._send_button = QPushButton("发送", self)
        self._send_button.clicked.connect(self._on_send_clicked)
        input_layout.addWidget(self._send_button)

        self._fill_button = QPushButton("填入", self)
        self._fill_button.clicked.connect(self._on_fill_clicked)
        input_layout.addWidget(self._fill_button)

        root_layout.addLayout(input_layout)

    def _on_send_clicked(self) -> None:
        """发送按钮点击或回车：发出 message_sent 信号并追加到历史。"""
        text = self._input_box.text().strip()
        if not text:
            return
        self._input_box.clear()
        self.append_message("user", text)
        self.message_sent.emit(text)

    def _on_fill_clicked(self) -> None:
        """填入按钮点击：发出 fill_clicked 信号。"""
        self.fill_clicked.emit()

    def append_message(self, role: str, text: str) -> None:
        """追加一条消息到对话历史显示区。

        Args:
            role: 消息角色，取值 "user" / "assistant" / "system"。
                其他值统一按 "system" 处理。
            text: 消息文本，支持多行。
        """
        normalized_role = role if role in _ROLE_PREFIX else "system"
        self._history.append((normalized_role, text))

        self._append_html(normalized_role, text)
        self._history_view.ensureCursorVisible()

    def update_last_progress(self, tag: str, text: str) -> None:
        """流式更新进度：复用最后一条同 tag 的 system 消息，避免刷屏。

        如果最后一条消息的 tag 与给定 tag 相同，则原地更新文本；
        否则追加一条新的 system 消息。tag 存储在 history 元组中。

        Args:
            tag: 进度标签（如 "openhuman_progress"），用于识别是否复用。
            text: 进度文本。
        """
        if self._history and self._history[-1][0] == tag:
            # 原地更新：替换最后一条消息的文本
            self._history[-1] = (tag, text)
            # 重建整个历史视图（简单可靠，进度消息不长）
            self._history_view.clear()
            for role, content in self._history:
                if role in _ROLE_PREFIX:
                    self._append_html(role, content)
                else:
                    # tag 类型的进度消息，用 system 颜色显示
                    self._append_html("system", content)
        else:
            # 追加新进度消息（用 tag 作为 role 标记）
            self._history.append((tag, text))
            self._append_html("system", text)
        self._history_view.ensureCursorVisible()

    def _append_html(self, role: str, text: str) -> None:
        """将一条消息以 HTML 形式追加到历史视图。"""
        normalized_role = role if role in _ROLE_PREFIX else "system"
        prefix = _ROLE_PREFIX[normalized_role]
        color = _ROLE_COLOR[normalized_role]

        escaped_lines = [_escape_html(line) for line in text.splitlines() or [""]]
        escaped_text = "<br>".join(escaped_lines)

        cursor = self._history_view.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.insertHtml(
            f'<div><span style="color:{color};"><b>{_escape_html(prefix)}</b>'
            f'{escaped_text}</span></div>'
        )
        cursor.insertText("\n")
        self._history_view.setTextCursor(cursor)

    def get_last_reply(self) -> str:
        """返回最后一条助手回复文本。

        Returns:
            最后一条 role="assistant" 的消息文本；不存在时返回空字符串。
        """
        for role, text in reversed(self._history):
            if role == "assistant":
                return text
        return ""

    def clear_history(self) -> None:
        """清空对话历史。"""
        self._history.clear()
        self._history_view.clear()

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 - Qt 命名约定
        """窗口级键盘事件：Esc 清空输入框（不关闭窗口）。"""
        if event.key() == Qt.Key.Key_Escape:
            self._input_box.clear()
            return
        super().keyPressEvent(event)
