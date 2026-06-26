"""桌宠头顶处理项叠加层。

当用户点击操作项的 → 按钮后，候选框关闭，在桌宠头顶上方生成
"正在处理项"卡片。卡片右侧有转圈指示器，处理完成后转圈变 ✓。
点击 ✓ 项可恢复候选框显示结果。多个处理项向上叠加。

视觉结构（BottomToTop 布局）::

    ┌─────────────────────────┐
    │ [摘要文本…]  ✓          │  ← 最旧的处理项（顶部）
    ├─────────────────────────┤
    │ [摘要文本…]  ⟳          │  ← 最新的处理项（底部）
    └─────────────────────────┘
            🐱 桌宠
"""
from __future__ import annotations

from PyQt6.QtCore import Qt, QTimer, QRectF, pyqtSignal
from PyQt6.QtGui import QColor, QFont, QPainter, QPen
from PyQt6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QVBoxLayout,
    QWidget,
)

# 处理项卡片固定宽度
_ITEM_WIDTH = 140
# 单个处理项高度
_ITEM_HEIGHT = 24
# 卡片间距
_ITEM_SPACING = 3
# 桌宠头顶到 overlay 底部的间距
_ANCHOR_GAP = 4


class _Spinner(QWidget):
    """自绘旋转加载指示器（蓝色弧线旋转）。"""

    def __init__(self, size: int = 16, parent: QWidget | None = None):
        super().__init__(parent)
        self._size = size
        self.setFixedSize(size, size)
        self._angle = 0
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._on_tick)
        self._timer.start(50)  # 50ms 刷新 → 20fps

    def _on_tick(self) -> None:
        self._angle = (self._angle + 30) % 360
        self.update()

    def stop(self) -> None:
        """停止转圈定时器，避免完成后持续触发 paintEvent。"""
        self._timer.stop()

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        cx = self._size / 2
        cy = self._size / 2
        painter.translate(cx, cy)
        painter.rotate(self._angle)
        pen = QPen(QColor(80, 160, 240), 2)
        painter.setPen(pen)
        margin = 2
        rect = QRectF(
            -cx + margin,
            -cy + margin,
            self._size - 2 * margin,
            self._size - 2 * margin,
        )
        # drawArc 以 1/16 度为单位，270° → 270*16
        painter.drawArc(rect, 0, 270 * 16)


class _TaskItem(QFrame):
    """单个处理项卡片：[摘要文本] [转圈/✓]。

    处理中时右侧显示转圈（不可点击）；
    完成后转圈变 ✓（可点击，发出 clicked 信号）。
    """

    clicked = pyqtSignal(int)  # item_id

    def __init__(
        self,
        item_id: int,
        summary: str,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._item_id = item_id
        self._done = False
        self._result = ""

        self.setObjectName("TaskItem")
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setFixedHeight(_ITEM_HEIGHT)
        self.setFixedWidth(_ITEM_WIDTH)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 2, 10, 2)
        layout.setSpacing(6)

        # 摘要文本（截断显示）
        self._summary_label = QLabel(summary)
        self._summary_label.setObjectName("TaskSummary")
        self._summary_label.setWordWrap(False)
        layout.addWidget(self._summary_label, 1)

        # 转圈指示器
        self._spinner = _Spinner(14, self)
        layout.addWidget(self._spinner)

        # ✓ 完成标记（默认隐藏）
        self._check_label = QLabel("✓")
        self._check_label.setObjectName("TaskCheck")
        self._check_label.setFixedSize(14, 14)
        self._check_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._check_label.hide()
        layout.addWidget(self._check_label)

        # 应用样式
        self.setStyleSheet(
            """
            #TaskItem {
                background: rgba(38, 38, 42, 230);
                border-radius: 6px;
                border: 1px solid rgba(80, 160, 240, 80);
            }
            #TaskSummary {
                color: #d4d4d4;
                font-size: 11px;
            }
            #TaskCheck {
                color: #4ec9b0;
                font-size: 13px;
                font-weight: bold;
            }
            """
        )

    @property
    def item_id(self) -> int:
        return self._item_id

    @property
    def is_done(self) -> bool:
        return self._done

    @property
    def result(self) -> str:
        return self._result

    def set_done(self, result: str) -> None:
        """标记完成：转圈隐藏，显示 ✓。"""
        self._done = True
        self._result = result
        # 停止 spinner 的定时器，避免完成后仍持续触发 paintEvent
        self._spinner.stop()
        self._spinner.hide()
        self._check_label.show()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        """点击完成的 ✓ 项发出 clicked 信号。"""
        if event.button() == Qt.MouseButton.LeftButton and self._done:
            self.clicked.emit(self._item_id)
        event.accept()


class TaskOverlay(QWidget):
    """桌宠头顶的处理项叠加层。

    多个处理项从下往上叠加（BottomToTop 布局）。转圈表示处理中，
    ✓ 表示完成。点击 ✓ 项发出 result_clicked 信号。

    信号:
        result_clicked(int, str): 用户点击完成的处理项，参数为 (item_id, result_text)。

    用法::

        overlay = TaskOverlay()
        overlay.anchor_to(pet.x(), pet.y(), pet_size)
        item_id = overlay.add_task("正在读取文件…")
        # ... 异步处理 ...
        overlay.complete_task(item_id, "操作结果文本")
    """

    result_clicked = pyqtSignal(int, str)  # item_id, result_text

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._items: dict[int, _TaskItem] = {}
        self._next_id = 0

        # 窗口属性：无边框、置顶、不在任务栏、半透明、不抢焦点
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

        # BottomToTop 布局：新项在底部，旧项往上推
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(_ITEM_SPACING)
        layout.setDirection(QVBoxLayout.Direction.BottomToTop)

        # 桌宠锚点（由 anchor_to 设置）
        self._pet_x = 0
        self._pet_y = 0
        self._pet_size = 64

    def add_task(self, summary: str) -> int:
        """添加一个处理项（转圈状态），返回 item_id。

        Args:
            summary: 处理项摘要文本（如操作描述）。

        Returns:
            item_id，用于后续 complete_task / remove_task。
        """
        item_id = self._next_id
        self._next_id += 1

        item = _TaskItem(item_id, summary, self)
        item.clicked.connect(self._on_item_clicked)
        self._items[item_id] = item

        # BottomToTop 布局下 insertWidget(0) 插入到最底部
        self.layout().insertWidget(0, item)

        self._reposition()
        self.show()
        return item_id

    def complete_task(self, item_id: int, result: str) -> None:
        """标记处理项完成（转圈变 ✓）。

        Args:
            item_id: add_task 返回的 ID。
            result: 处理结果文本，点击 ✓ 时通过 result_clicked 传出。
        """
        item = self._items.get(item_id)
        if item:
            item.set_done(result)

    def remove_task(self, item_id: int) -> None:
        """移除处理项（从 overlay 中删除）。"""
        item = self._items.pop(item_id, None)
        if item:
            self.layout().removeWidget(item)
            item.deleteLater()
            if not self._items:
                self.hide()
            else:
                self._reposition()

    def has_tasks(self) -> bool:
        """是否还有处理项（处理中或已完成）。"""
        return len(self._items) > 0

    def has_pending(self) -> bool:
        """是否还有处理中的项（未完成，转圈状态）。"""
        return any(not item.is_done for item in self._items.values())

    def anchor_to(self, pet_x: int, pet_y: int, pet_size: int) -> None:
        """定位到桌宠头顶上方。

        Args:
            pet_x: 桌宠窗口左上角 x 坐标。
            pet_y: 桌宠窗口左上角 y 坐标。
            pet_size: 桌宠尺寸（正方形边长）。
        """
        self._pet_x = pet_x
        self._pet_y = pet_y
        self._pet_size = pet_size
        self._reposition()

    def _reposition(self) -> None:
        """重新计算位置：水平居中于桌宠，底部紧贴桌宠头顶。"""
        count = len(self._items)
        if count == 0:
            return
        # overlay 总高度 = N * item_height + (N-1) * spacing
        total_h = count * _ITEM_HEIGHT + (count - 1) * _ITEM_SPACING
        self.setFixedHeight(total_h)
        self.setFixedWidth(_ITEM_WIDTH)

        # 桌宠头顶中点
        pet_top_center_x = self._pet_x + self._pet_size // 2
        pet_top_y = self._pet_y
        # overlay 底部对齐桌宠头顶上方 _ANCHOR_GAP px
        overlay_x = pet_top_center_x - _ITEM_WIDTH // 2
        overlay_y = pet_top_y - total_h - _ANCHOR_GAP
        self.move(overlay_x, overlay_y)

    def _on_item_clicked(self, item_id: int) -> None:
        """用户点击完成的 ✓ 项。"""
        item = self._items.get(item_id)
        if item and item.is_done:
            self.result_clicked.emit(item_id, item.result)
