"""候选栏 UI — 在光标位置弹出无边框候选列表。

基于 PyQt6 的 QWidget，提供：
    - 在指定屏幕坐标（通常是光标位置）弹出候选列表
    - 每个候选项显示为一行：序号 + 标签 + 文本预览
    - 鼠标点击候选项触发 `selected` 信号
    - 数字键 1-9 快捷选择对应候选
    - Esc 键关闭并触发 `cancelled` 信号
    - 点击外部区域自动关闭
    - 深色背景、白色文字、hover 高亮、窗口置顶

候选数据结构：`Candidate(text, label, is_op)`，从
`inputmethod.agent.candidates` 导入。若该导入不可用（例如循环依赖），
则回退到本模块内定义的兼容 dataclass。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QKeyEvent
from PyQt6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QVBoxLayout,
    QWidget,
)

logger = logging.getLogger(__name__)

# 优先从 agent 模块导入 Candidate；不可用时回退到本地定义，避免循环依赖
try:
    from inputmethod.agent.candidates import Candidate as _ImportedCandidate

    Candidate = _ImportedCandidate  # type: ignore[assignment,misc]
except ImportError:  # pragma: no cover - 回退路径

    @dataclass
    class Candidate:  # type: ignore[no-redef]
        """候选文本数据类（本地回退定义，与 agent.candidates.Candidate 兼容）。

        Attributes:
            text: 候选文本内容。
            label: 候选标签（原话/补正/润色/正式/翻译）。
            is_op: 是否为 Agent 操作项候选，默认 False。
        """

        text: str
        label: str
        is_op: bool = False


# 样式表：深色背景、白色文字、hover 高亮
_STYLESHEET = """
QFrame#CandidateBarRoot {
    background-color: #2d2d2d;
    border: 1px solid #3d3d3d;
    border-radius: 6px;
}
QFrame#CandidateItem {
    background-color: #2d2d2d;
    border: none;
    border-radius: 4px;
}
QFrame#CandidateItem:hover {
    background-color: #094771;
}
QLabel {
    color: #ffffff;
    background: transparent;
}
QLabel#CandidateIndex {
    color: #4ec9b0;
    font-weight: bold;
}
QLabel#CandidateLabel {
    color: #dcdcaa;
}
QLabel#CandidateText {
    color: #ffffff;
}
QLabel#CandidateOpText {
    color: #ce9178;
    font-style: italic;
}
QLabel#CandidateCheck {
    color: #4ec9b0;
    font-weight: bold;
    font-size: 14px;
    border-radius: 3px;
}
QLabel#CandidateCheck:hover {
    background-color: #094771;
    color: #ffffff;
}
QLineEdit#CandidateEdit {
    background-color: #1e1e1e;
    color: #ffffff;
    border: 1px solid #4ec9b0;
    border-radius: 3px;
    padding: 0px 4px;
    selection-background-color: #264f78;
}
"""


class _CandidateItem(QFrame):
    """单个候选项行控件。

    内部布局：[序号] [标签] [文本预览/编辑框] [✓采纳按钮]

    交互：
        - 单击文本：进入编辑模式（QLineEdit 替换 QLabel，全选文本）
        - 点击 ✓：采纳当前内容（编辑后的或原始的），发出 accepted 信号
        - 编辑模式 Enter：将编辑后文本作为意见重新提交，发出 resubmitted 信号
        - 编辑模式 Esc：取消编辑，恢复显示
    """

    accepted = pyqtSignal(int, str)  # 候选项索引, 最终文本（可能是编辑后的）
    dispatched = pyqtSignal(int, str)  # 候选项索引, 文本（操作项点击 → 派发到后台处理）
    resubmitted = pyqtSignal(int, str)  # 候选项索引, 编辑后文本（作为意见重新提交）
    editing_started = pyqtSignal(int)  # 候选项索引，通知父组件关闭其他编辑

    def __init__(
        self,
        index: int,
        candidate: Candidate,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("CandidateItem")
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setMouseTracking(True)
        self.setFixedHeight(28)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        self._index = index
        self._candidate = candidate
        self._editing = False
        self._dispatch_mode = candidate.is_op  # 操作项默认派发模式

        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 2, 8, 2)
        layout.setSpacing(8)

        # 序号标签（1-9）
        index_label = QLabel(str(index + 1))
        index_label.setObjectName("CandidateIndex")
        index_label.setFixedWidth(16)
        layout.addWidget(index_label)

        # 标签（原话/人格补正/意见/操作）
        label_label = QLabel(candidate.label)
        label_label.setObjectName("CandidateLabel")
        label_label.setFixedWidth(48)
        layout.addWidget(label_label)

        # 文本预览（操作项使用不同颜色）
        self._text_label = QLabel(candidate.text)
        self._text_label.setObjectName(
            "CandidateOpText" if candidate.is_op else "CandidateText"
        )
        self._text_label.setWordWrap(False)
        # 限制文本最大宽度，确保 ✓ 按钮始终可见
        self._text_label.setMaximumWidth(450)
        self._text_label.setMinimumWidth(50)
        layout.addWidget(self._text_label, 1)

        # 编辑框（默认隐藏，双击时显示）
        self._edit_box = QLineEdit()
        self._edit_box.setObjectName("CandidateEdit")
        self._edit_box.setText(candidate.text)
        self._edit_box.hide()
        self._edit_box.returnPressed.connect(self._on_edit_accept)
        self._edit_box.installEventFilter(self)  # 捕获 Esc 键
        layout.addWidget(self._edit_box, 1)

        # ✓/→ 采纳/派发按钮（操作项显示 →，普通项显示 ✓）
        btn_text = "→" if candidate.is_op else "✓"
        self._check_label = QLabel(btn_text)
        self._check_label.setObjectName("CandidateCheck")
        self._check_label.setFixedWidth(22)
        self._check_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._check_label.setCursor(Qt.CursorShape.PointingHandCursor)
        self._check_label.setToolTip("点击派发到 Agent" if candidate.is_op else "点击采纳")
        layout.addWidget(self._check_label)

    def set_dispatch_mode(self, enabled: bool) -> None:
        """动态切换按钮：✓ 采纳 ↔ → 派发。

        当 OpenHuman 被唤起处理时，人格补正行的 ✓ 切换为 →，
        让用户可以选择派发到后台而非等待。
        """
        if enabled:
            self._check_label.setText("→")
            self._check_label.setToolTip("点击派发到后台处理")
            self._dispatch_mode = True
        else:
            self._check_label.setText("✓")
            self._check_label.setToolTip("点击采纳")
            self._dispatch_mode = False

    def update_text(self, text: str) -> None:
        """更新候选项的文本内容（用于流式打字机效果）。"""
        self._text_label.setText(text)
        if not self._editing:
            self._edit_box.setText(text)
        self._candidate = Candidate(
            text=text,
            label=self._candidate.label,
            is_op=self._candidate.is_op,
        )

    def start_editing(self) -> None:
        """进入编辑模式：隐藏 QLabel，显示 QLineEdit 并全选。

        注意：候选栏窗口设置了 WA_ShowWithoutActivating，默认不接受焦点。
        编辑时需要临时清除该属性并激活窗口，让 QLineEdit 能获得输入焦点。
        """
        if self._editing:
            return
        # 通知父组件关闭其他候选项的编辑模式
        self.editing_started.emit(self._index)
        self._editing = True
        self._edit_box.setText(self._text_label.text())
        self._text_label.hide()
        self._edit_box.show()
        # 临时清除 WA_ShowWithoutActivating，激活窗口让 QLineEdit 获得输入焦点
        win = self.window()
        win.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, False)
        win.activateWindow()
        win.raise_()
        self._edit_box.setFocus(Qt.FocusReason.OtherFocusReason)
        self._edit_box.selectAll()

    def _stop_editing(self) -> None:
        """退出编辑模式，恢复 QLabel 显示。"""
        if not self._editing:
            return
        self._editing = False
        self._edit_box.hide()
        self._text_label.show()

    def _on_edit_accept(self) -> None:
        """编辑框按 Enter：根据候选项类型决定行为。

        - "意见"行：将编辑后文本作为意见重新提交（发出 resubmitted 信号）
        - 其他行：采纳编辑后文本（发出 accepted 信号）
        """
        edited_text = self._edit_box.text().strip()
        if not edited_text:
            return
        self._stop_editing()
        self._text_label.setText(edited_text)
        self._candidate = Candidate(
            text=edited_text,
            label=self._candidate.label,
            is_op=self._candidate.is_op,
        )
        if self._candidate.label == "意见":
            self.resubmitted.emit(self._index, edited_text)
        else:
            self.accepted.emit(self._index, edited_text)

    def eventFilter(self, obj, event) -> bool:  # noqa: N802 - Qt 命名约定
        """捕获编辑框的 Esc 键：取消编辑。"""
        from PyQt6.QtCore import QEvent

        if obj is self._edit_box and event.type() == QEvent.Type.KeyPress:
            if event.key() == Qt.Key.Key_Escape:
                self._stop_editing()
                return True
        return super().eventFilter(obj, event)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802 - Qt 命名约定
        """吞掉双击事件，避免与单击编辑冲突。"""
        event.accept()

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt 命名约定
        """单击文本区域进入编辑模式；点击 ✓/→ 按钮采纳或派发。"""
        if event.button() == Qt.MouseButton.LeftButton:
            child = self.childAt(event.position().toPoint())
            if child is self._check_label:
                # 点击 ✓/→：采纳或派发当前内容
                if self._editing:
                    text = self._edit_box.text().strip()
                    self._stop_editing()
                    if text:
                        self._text_label.setText(text)
                        self._candidate = Candidate(
                            text=text,
                            label=self._candidate.label,
                            is_op=self._candidate.is_op,
                        )
                else:
                    text = self._text_label.text()
                if text:
                    # 派发模式（→）派发到后台处理；普通模式（✓）采纳
                    if self._dispatch_mode:
                        self.dispatched.emit(self._index, text)
                    else:
                        self.accepted.emit(self._index, text)
                return
            else:
                # 单击文本区域：进入编辑模式
                self.start_editing()
                return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt 命名约定
        """吞掉 release 事件，避免父窗口误判为外部点击。"""
        event.accept()


class CandidateBar(QWidget):
    """候选栏弹窗 — 在指定位置显示候选列表。

    信号：
        selected(str, str): 用户选中候选项，参数为 (text, label)。
        cancelled(): 用户取消（按 Esc 或点击外部区域）。

    使用示例::

        bar = CandidateBar()
        bar.selected.connect(lambda text, label: print("选中:", text, label))
        bar.cancelled.connect(lambda: print("取消"))
        bar.show_at(100, 200, candidates)
    """

    selected = pyqtSignal(str, str)
    cancelled = pyqtSignal()
    resubmitted = pyqtSignal(str)  # 编辑后文本（作为意见重新提交）
    dispatched = pyqtSignal(str, str)  # 操作项文本, 标签（点击 → 派发到后台处理）

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        # 无边框、置顶、工具窗口（不在任务栏显示）
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        # 透明对鼠标事件：用于实现"点击外部关闭"时，
        # 让外部点击穿透到下层窗口，再通过事件过滤器捕获
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, False)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

        self.setStyleSheet(_STYLESHEET)
        # 限制候选栏最大宽度，确保 ✓ 按钮始终可见
        self.setMaximumWidth(600)

        self._candidates: list[Candidate] = []
        self._items: list[_CandidateItem] = []
        self._editing_item: _CandidateItem | None = None  # 当前正在编辑的候选项
        self._saved_foreground_hwnd: int | None = None  # 编辑前的前台窗口句柄

        # 根容器
        self._root = QFrame(self)
        self._root.setObjectName("CandidateBarRoot")
        root_layout = QVBoxLayout(self)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.addWidget(self._root)

        # 候选项垂直布局
        self._list_layout = QVBoxLayout(self._root)
        self._list_layout.setContentsMargins(4, 4, 4, 4)
        self._list_layout.setSpacing(2)

        # 安装应用级事件过滤器，捕获候选栏外部的鼠标点击
        from PyQt6.QtWidgets import QApplication

        self._app = QApplication.instance()
        if self._app is not None:
            self._app.installEventFilter(self)

    def show_at(
        self,
        x: int,
        y: int,
        candidates: list[Candidate],
    ) -> None:
        """在指定屏幕坐标显示候选栏。

        Args:
            x: 屏幕横坐标（通常是光标位置）。
            y: 屏幕纵坐标。
            candidates: 候选列表，最多显示 9 项（对应数字键 1-9）。
        """
        # 保存当前前台窗口句柄（用户正在输入的窗口），用于编辑后恢复焦点
        self._save_foreground_window()

        self._set_candidates(candidates)
        self.adjustSize()

        # 修正位置避免溢出屏幕边界，再移动并显示
        new_x, new_y = self._adjust_position_to_screen(x, y)
        self.move(new_x, new_y)

        self.show()
        self.raise_()
        self.activateWindow()

    def add_candidate(self, candidate: Candidate) -> bool:
        """动态追加一个候选项到列表末尾。

        用于流式输出场景：先通过 show_at 显示原话候选，再通过本方法
        逐步追加 LLM 生成的候选。最多保留 9 项（数字键 1-9 上限）。

        Args:
            candidate: 要追加的候选项。

        Returns:
            bool: True 表示已追加；False 表示已达上限或候选栏不可见。
        """
        if not self.isVisible():
            return False
        if len(self._candidates) >= 9:
            return False

        index = len(self._candidates)
        self._candidates.append(candidate)

        item = _CandidateItem(index, candidate, self._root)
        item.accepted.connect(self._on_item_accepted)
        item.dispatched.connect(self._on_item_dispatched)
        item.resubmitted.connect(self._on_item_resubmitted)
        item.editing_started.connect(self._on_item_editing_started)
        self._list_layout.addWidget(item)
        self._items.append(item)

        # 重新调整大小以容纳新项
        self.adjustSize()
        # 重新修正位置，避免追加后溢出屏幕底部
        new_x, new_y = self._adjust_position_to_screen(self.x(), self.y())
        self.move(new_x, new_y)
        self.raise_()
        return True

    def update_last_candidate(self, text: str) -> None:
        """更新最后一个候选项的文本内容（用于流式打字机效果）。

        在流式生成人格补正时，先通过 add_candidate 添加占位候选，
        然后通过本方法逐步更新其文本，实现打字机效果。

        Args:
            text: 最新的完整累积文本。
        """
        if not self._items:
            return
        self._items[-1].update_text(text)
        # 同步更新候选数据
        if self._candidates:
            self._candidates[-1] = Candidate(
                text=text,
                label=self._candidates[-1].label,
                is_op=self._candidates[-1].is_op,
            )
        self.adjustSize()
        # 修正位置，避免文本变长后溢出屏幕
        new_x, new_y = self._adjust_position_to_screen(self.x(), self.y())
        self.move(new_x, new_y)

    def set_last_item_dispatch_mode(self, enabled: bool) -> None:
        """切换最后一个候选项（人格补正）的按钮：✓ 采纳 ↔ → 派发。

        当 OpenHuman 被唤起处理时调用，让用户可以选择派发到后台。
        """
        if self._items:
            self._items[-1].set_dispatch_mode(enabled)

    def clear_except_first(self) -> None:
        """清除除第一个候选项外的所有候选项。

        用于意见反馈模式：保留原话候选，清除人格补正等，
        然后添加意见行和重新生成的补正。
        """
        if len(self._items) <= 1:
            return

        # 移除除第一个外的所有控件
        for item in self._items[1:]:
            self._list_layout.removeWidget(item)
            item.deleteLater()
        self._items = self._items[:1]
        self._candidates = self._candidates[:1]

        self.adjustSize()

    def _set_candidates(self, candidates: list[Candidate]) -> None:
        """更新候选列表内容。"""
        # 清空旧控件
        for item in self._items:
            self._list_layout.removeWidget(item)
            item.deleteLater()
        self._items.clear()

        # 最多显示 9 项（对应数字键 1-9）
        self._candidates = list(candidates[:9])

        for i, candidate in enumerate(self._candidates):
            item = _CandidateItem(i, candidate, self._root)
            item.accepted.connect(self._on_item_accepted)
            item.dispatched.connect(self._on_item_dispatched)
            item.resubmitted.connect(self._on_item_resubmitted)
            item.editing_started.connect(self._on_item_editing_started)
            self._list_layout.addWidget(item)
            self._items.append(item)

    def _on_item_editing_started(self, index: int) -> None:
        """某个候选项开始编辑时，关闭其他候选项的编辑模式。"""
        for item in self._items:
            if item._index != index and item._editing:
                item._stop_editing()

    def _on_item_accepted(self, index: int, text: str) -> None:
        """候选项被采纳（点击 ✓）时发出 selected 信号并关闭。"""
        self._editing_item = None
        candidate = None
        if 0 <= index < len(self._candidates):
            candidate = self._candidates[index]
        # 先关闭并恢复焦点到原输入窗口，再发出 selected 信号触发文本注入
        self._close()
        if candidate is not None:
            self.selected.emit(text, candidate.label)

    def _on_item_dispatched(self, index: int, text: str) -> None:
        """操作项被派发（点击 →）时发出 dispatched 信号并关闭候选栏。

        与 _on_item_accepted 不同：操作项不直接注入文本，而是派发到
       后台 Agent 处理，处理结果通过桌宠头顶的处理项叠加层展示。
        """
        self._editing_item = None
        candidate = None
        if 0 <= index < len(self._candidates):
            candidate = self._candidates[index]
        self._close()
        if candidate is not None:
            self.dispatched.emit(text, candidate.label)

    def _on_item_resubmitted(self, index: int, text: str) -> None:
        """候选项编辑后按 Enter：将编辑文本作为意见重新提交。

        不关闭候选栏，发出 resubmitted 信号让父组件重新生成补正。
        """
        self._editing_item = None
        self.resubmitted.emit(text)

    def _adjust_position_to_screen(self, x: int, y: int) -> tuple[int, int]:
        """修正窗口位置，避免溢出屏幕边界。

        Args:
            x: 期望的屏幕横坐标。
            y: 期望的屏幕纵坐标。

        Returns:
            修正后的 (x, y) 坐标。
        """
        from PyQt6.QtCore import QPoint
        from PyQt6.QtGui import QGuiApplication

        # 根据期望位置查找所在屏幕，找不到则回退到主屏幕
        screen = QGuiApplication.screenAt(QPoint(x, y))
        if screen is None:
            screen = QGuiApplication.primaryScreen()
        if screen is None:
            return x, y

        geo = screen.availableGeometry()
        w = self.width()
        h = self.height()

        new_x = x
        new_y = y
        if x + w > geo.right():
            new_x = geo.right() - w
        if y + h > geo.bottom():
            new_y = max(geo.top(), y - h)
        if new_x < geo.left():
            new_x = geo.left()
        if new_y < geo.top():
            new_y = geo.top()

        return new_x, new_y

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 - Qt 命名约定
        """键盘事件：数字键 1-9 选择对应候选，Esc 关闭。"""
        key = event.key()

        # Esc 关闭
        if key == Qt.Key.Key_Escape:
            self.cancelled.emit()
            self._close()
            return

        # 数字键 1-9 快捷选择
        key_1 = int(Qt.Key.Key_1)
        key_9 = int(Qt.Key.Key_9)
        if key_1 <= int(key) <= key_9:
            index = int(key) - key_1
            if 0 <= index < len(self._candidates):
                candidate = self._candidates[index]
                self.selected.emit(candidate.text, candidate.label)
                self._close()
                return

        super().keyPressEvent(event)

    def eventFilter(self, obj, event) -> bool:  # noqa: N802 - Qt 命名约定
        """应用级事件过滤器：捕获候选栏外部的鼠标点击，自动关闭。

        使用几何范围检查（而非 isAncestorOf）判断点击是否在候选栏内部，
        避免 start_editing() 中 activateWindow() 导致事件目标变化时误判。
        """
        from PyQt6.QtCore import QEvent
        from PyQt6.QtGui import QMouseEvent

        if not self.isVisible():
            return super().eventFilter(obj, event)

        # 仅关注鼠标按下事件
        if event.type() != QEvent.Type.MouseButtonPress:
            return super().eventFilter(obj, event)

        # 用全局坐标判断点击是否在候选栏窗口范围内
        if isinstance(event, QMouseEvent):
            global_pos = event.globalPosition().toPoint()
            if self.geometry().contains(global_pos):
                return False  # 内部点击，放行

        # 点击发生在候选栏外部，触发取消并关闭
        self.cancelled.emit()
        self._close()
        # 不消费事件，让目标窗口继续处理
        return False

    def _close(self) -> None:
        """隐藏并清理候选栏。"""
        # 关闭所有编辑模式
        for item in self._items:
            if item._editing:
                item._stop_editing()
        self._editing_item = None
        # 恢复焦点到原输入窗口（编辑模式可能抢走了焦点）
        self._restore_foreground_window()
        self.hide()

    def _save_foreground_window(self) -> None:
        """保存当前前台窗口句柄，用于编辑后恢复焦点。

        在 show_at 时调用，此时用户正在输入的窗口仍持有焦点
        （候选栏使用 WA_ShowWithoutActivating 不抢焦点）。
        仅在尚未保存时才保存，避免重复显示时覆盖为候选栏自身。
        """
        if self._saved_foreground_hwnd is not None:
            return
        try:
            import ctypes
            hwnd = ctypes.windll.user32.GetForegroundWindow()
            if hwnd != 0:
                self._saved_foreground_hwnd = hwnd
        except Exception:
            pass

    def _restore_foreground_window(self) -> None:
        """恢复之前保存的前台窗口焦点。

        编辑模式下 activateWindow() 会抢走原输入窗口的焦点，
        此方法在采纳/取消时将焦点归还，确保后续 Ctrl+V 注入到正确窗口。
        """
        hwnd = self._saved_foreground_hwnd
        if hwnd is None:
            return
        self._saved_foreground_hwnd = None
        try:
            import ctypes
            import time
            # 恢复 WA_ShowWithoutActivating，避免候选栏隐藏时再次抢焦点
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
            ctypes.windll.user32.SetForegroundWindow(hwnd)
            # 短暂等待 OS 完成焦点切换，确保后续 Ctrl+V 注入到正确窗口
            time.sleep(0.05)
        except Exception:
            pass

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt 命名约定
        """窗口关闭时触发 cancelled 信号。"""
        self.cancelled.emit()
        super().closeEvent(event)
