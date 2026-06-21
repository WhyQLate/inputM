"""系统托盘图标模块。

基于 PyQt6 的 QSystemTrayIcon，提供右键菜单：
显示桌宠、隐藏桌宠、退出。
"""
from __future__ import annotations

try:
    from PyQt6.QtCore import Qt, QObject, pyqtSignal
    from PyQt6.QtGui import QColor, QFont, QIcon, QPainter, QPixmap
    from PyQt6.QtWidgets import QMenu, QSystemTrayIcon
except ImportError as exc:  # pragma: no cover
    raise ImportError(
        "PyQt6 未安装。请通过以下命令安装输入法所需依赖：\n"
        '    pip install -e ".[inputmethod]"\n'
        "或直接安装 PyQt6：\n"
        "    pip install PyQt6"
    ) from exc


class TrayIcon(QSystemTrayIcon):
    """系统托盘图标。

    提供右键菜单：显示桌宠、隐藏桌宠、退出。
    通过信号通知外部进行相应操作。

    Args:
        parent: 父对象。
    """

    # 退出信号
    quit_clicked = pyqtSignal()
    # 显示桌宠信号
    show_pet_clicked = pyqtSignal()
    # 隐藏桌宠信号
    hide_pet_clicked = pyqtSignal()

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self.setIcon(self._make_icon())

        # 右键菜单
        menu = QMenu()
        show_action = menu.addAction("显示桌宠")
        hide_action = menu.addAction("隐藏桌宠")
        menu.addSeparator()
        quit_action = menu.addAction("退出")

        # 信号转发
        show_action.triggered.connect(self.show_pet_clicked)
        hide_action.triggered.connect(self.hide_pet_clicked)
        quit_action.triggered.connect(self.quit_clicked)

        self.setContextMenu(menu)

    def _make_icon(self) -> QIcon:
        """自绘一个简单的托盘图标（蓝色圆形 + 字母 E）。"""
        size = 64
        pixmap = QPixmap(size, size)
        pixmap.fill(QColor(0, 0, 0, 0))  # 透明背景

        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        # 圆形背景
        painter.setBrush(QColor(80, 160, 240))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawEllipse(4, 4, size - 8, size - 8)

        # 字母 E（evomap）
        font = QFont()
        font.setPointSize(28)
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(QColor(255, 255, 255))
        painter.drawText(pixmap.rect(), Qt.AlignmentFlag.AlignCenter, "E")

        painter.end()
        return QIcon(pixmap)
