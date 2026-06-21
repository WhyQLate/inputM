"""桌宠悬浮窗模块。

基于 PyQt6 实现的桌面常驻悬浮窗，支持 GIF 动画、自绘 emoji、
鼠标拖拽、双击信号和状态切换。
"""
from __future__ import annotations

from pathlib import Path

try:
    from PyQt6.QtCore import Qt, QPoint, pyqtSignal
    from PyQt6.QtGui import (
        QColor,
        QFont,
        QGuiApplication,
        QMovie,
        QPainter,
        QPen,
        QPixmap,
    )
    from PyQt6.QtWidgets import QLabel, QWidget
except ImportError as exc:  # pragma: no cover
    raise ImportError(
        "PyQt6 未安装。请通过以下命令安装输入法所需依赖：\n"
        '    pip install -e ".[inputmethod]"\n'
        "或直接安装 PyQt6：\n"
        "    pip install PyQt6"
    ) from exc


# 项目根目录（inputmethod/ui/pet.py → 上溯 3 级到 inputM 根）
_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
# 桌宠素材目录
_PET_ASSETS_DIR = _PROJECT_ROOT / "assets" / "pet"


# 各状态对应的配置：边框颜色、emoji 表情、图片文件名
_STATE_CONFIG = {
    "idle":      {"color": QColor(120, 200, 120), "emoji": "🐱", "image": "idle.png"},
    "listening": {"color": QColor(80, 160, 240),  "emoji": "👂", "image": "listening.png"},
    "thinking":  {"color": QColor(240, 180, 60),  "emoji": "💭", "image": "thinking.png"},
    "offline":   {"color": QColor(180, 80, 80),   "emoji": "💤", "image": "offline.gif"},
}


class PetWindow(QWidget):
    """桌宠悬浮窗。

    无边框、置顶、半透明的桌面常驻窗口。支持鼠标拖拽移动、
    双击触发信号、状态切换显示不同边框颜色和表情。

    Args:
        pet_size: 桌宠图标尺寸（像素），默认 64。
        parent: 父控件。
    """

    # 双击桌宠时发出的信号
    double_clicked = pyqtSignal()

    def __init__(self, pet_size: int = 64, parent: QWidget | None = None):
        super().__init__(parent)
        self._pet_size = int(pet_size)
        self._state = "idle"
        self._drag_offset: QPoint | None = None

        # 窗口属性：无边框、置顶、不在任务栏显示、半透明背景
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

        # 固定尺寸
        self.setFixedSize(self._pet_size, self._pet_size)

        # 用于显示 GIF 的 QLabel（略小于窗口，留出边框空间）
        self._label = QLabel(self)
        self._label.setGeometry(4, 4, self._pet_size - 8, self._pet_size - 8)
        self._label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._movie: QMovie | None = None

        # 初始状态
        self.set_state("idle")

        # 初始位置：屏幕右下角
        self._move_to_bottom_right()

    # --- 公开接口 ---

    def set_state(self, state: str) -> None:
        """切换桌宠状态。

        Args:
            state: 状态名，取值 ∈ {"idle", "listening", "thinking", "offline"}。
                未知状态会被归一化为 "idle"。
        """
        if state not in _STATE_CONFIG:
            state = "idle"
        self._state = state
        self._load_visual(_STATE_CONFIG[state])
        self.update()

    @property
    def state(self) -> str:
        """当前桌宠状态。"""
        return self._state

    # --- 拖拽与双击 ---

    def mousePressEvent(self, event) -> None:  # noqa: N802
        """按下鼠标开始拖拽。"""
        if event.button() == Qt.MouseButton.LeftButton:
            # 记录鼠标按下时相对窗口左上角的偏移
            self._drag_offset = (
                event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            )
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        """拖拽移动窗口。"""
        if (
            self._drag_offset is not None
            and event.buttons() & Qt.MouseButton.LeftButton
        ):
            self.move(event.globalPosition().toPoint() - self._drag_offset)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        """松开鼠标结束拖拽。"""
        self._drag_offset = None
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        """双击触发信号。"""
        if event.button() == Qt.MouseButton.LeftButton:
            self.double_clicked.emit()
        super().mouseDoubleClickEvent(event)

    # --- 绘制 ---

    def paintEvent(self, event) -> None:  # noqa: N802
        """自绘半透明背景、状态边框，以及无 GIF 时的 emoji。"""
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        cfg = _STATE_CONFIG[self._state]
        size = self._pet_size

        # 半透明圆形背景
        painter.setBrush(QColor(255, 255, 255, 60))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawEllipse(1, 1, size - 2, size - 2)

        # 状态边框
        pen = QPen(cfg["color"], 2)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawEllipse(1, 1, size - 2, size - 2)

        # 无 GIF 时自绘 emoji
        if self._movie is None:
            font = QFont()
            font.setPointSize(int(size * 0.45))
            painter.setFont(font)
            painter.setPen(QColor(40, 40, 40))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, cfg["emoji"])

        painter.end()

    # --- 内部实现 ---

    def _load_visual(self, cfg: dict) -> None:
        """加载视觉资源：优先 PNG/GIF，否则自绘 emoji。"""
        # 清理旧资源
        if self._movie is not None:
            self._movie.stop()
            self._movie = None
        self._label.setMovie(None)
        self._label.clear()
        self._label.setPixmap(QPixmap())

        # 尝试加载状态对应的图片
        image_path = _PET_ASSETS_DIR / cfg["image"]
        if not image_path.is_file():
            return

        suffix = image_path.suffix.lower()
        if suffix == ".gif":
            movie = QMovie(str(image_path))
            if movie.isValid():
                movie.setScaledSize(self._label.size())
                self._label.setMovie(movie)
                movie.start()
                self._movie = movie
        elif suffix in (".png", ".jpg", ".jpeg", ".bmp"):
            pixmap = QPixmap(str(image_path))
            if not pixmap.isNull():
                pixmap = pixmap.scaled(
                    self._label.size(),
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
                self._label.setPixmap(pixmap)

    def _move_to_bottom_right(self) -> None:
        """将窗口移动到屏幕右下角，留出 32px 边距。"""
        screen = QGuiApplication.primaryScreen()
        if screen is None:
            return
        geo = screen.availableGeometry()
        margin = 32
        x = geo.right() - self._pet_size - margin
        y = geo.bottom() - self._pet_size - margin
        self.move(x, y)
