"""桌宠悬浮窗模块。

基于 PyQt6 实现的桌面常驻悬浮窗，支持 GIF 动画、自绘 emoji、
鼠标拖拽、双击信号、右键菜单和状态切换。
"""
from __future__ import annotations

from pathlib import Path

try:
    from PyQt6.QtCore import Qt, QPoint, pyqtSignal
    from PyQt6.QtGui import (
        QAction,
        QColor,
        QFont,
        QGuiApplication,
        QMovie,
        QPainter,
        QPen,
        QPixmap,
    )
    from PyQt6.QtWidgets import QLabel, QMenu, QWidget
except ImportError as exc:  # pragma: no cover
    raise ImportError(
        "PyQt6 未安装。请通过以下命令安装输入法所需依赖：\n"
        '    pip install -e ".[inputmethod]"\n'
        "或直接安装 PyQt6：\n"
        "    pip install PyQt6"
    ) from exc


# 项目根目录（inputmethod/ui/pet.py → 上溯 3 级到 inputM 根）
_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
# 桌宠素材根目录（下含 cat/、business/ 等子目录）
_PET_ASSETS_ROOT = _PROJECT_ROOT / "assets" / "pet"


# 各状态对应的配置：边框颜色、emoji 表情、图片文件名
# 图片文件名会与当前人格的 asset_dir 拼接成完整路径
_STATE_CONFIG = {
    "idle":      {"color": QColor(120, 200, 120), "emoji": "🐱", "image": "idle.png"},
    "listening": {"color": QColor(80, 160, 240),  "emoji": "👂", "image": "listening.png"},
    "thinking":  {"color": QColor(240, 180, 60),  "emoji": "💭", "image": "thinking.png"},
    "offline":   {"color": QColor(180, 80, 80),   "emoji": "💤", "image": "offline.gif"},
}


class PetWindow(QWidget):
    """桌宠悬浮窗。

    无边框、置顶、半透明的桌面常驻窗口。支持鼠标拖拽移动、
    双击触发信号、右键弹出人格切换菜单、状态切换显示不同边框颜色和表情。

    Args:
        pet_size: 桌宠图标尺寸（像素），默认 64。
        persona_id: 初始人格 ID，默认 "cat"。
        parent: 父控件。
    """

    # 双击桌宠时发出的信号
    double_clicked = pyqtSignal()
    # 人格切换时发出的信号：传递 persona_id
    persona_changed = pyqtSignal(str)
    # 桌宠位置变化时发出的信号（拖拽或初始定位后）
    # 用于让 TaskOverlay 等附属 UI 跟随桌宠移动
    moved = pyqtSignal()

    def __init__(
        self,
        pet_size: int = 64,
        persona_id: str = "cat",
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._pet_size = int(pet_size)
        self._state = "idle"
        self._drag_offset: QPoint | None = None
        self._persona_id = persona_id
        self._persona_asset_dir = persona_id  # 资产子目录名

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

    @property
    def persona_id(self) -> str:
        """当前人格 ID。"""
        return self._persona_id

    def set_persona(self, persona_id: str, asset_dir: str = "") -> None:
        """切换人格（更新资产目录并重新加载视觉资源）。

        Args:
            persona_id: 人格 ID（如 "cat"、"business"）。
            asset_dir: 资产子目录名，空则使用 persona_id。
        """
        self._persona_id = persona_id
        self._persona_asset_dir = asset_dir or persona_id
        # 重新加载当前状态的视觉资源
        self._load_visual(_STATE_CONFIG[self._state])
        self.update()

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
            self.moved.emit()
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

    def contextMenuEvent(self, event) -> None:  # noqa: N802
        """右键弹出人格切换菜单。"""
        menu = QMenu(self)
        menu.setWindowTitle("切换人格")

        # 从配置中获取人格列表
        try:
            from inputmethod.config import InputMethodConfig
            config = InputMethodConfig()
            personas = config.list_personas()
            custom_personas = config.list_custom_personas()
            custom_ids = {pid for pid, _ in custom_personas}
        except Exception:
            personas = [("cat", "猫娘"), ("business", "商务助手")]
            custom_ids = set()

        for pid, pname in personas:
            action = QAction(pname, menu)
            action.setCheckable(True)
            action.setChecked(pid == self._persona_id)
            action.triggered.connect(lambda checked, p=pid: self._on_persona_selected(p))
            menu.addAction(action)

        menu.addSeparator()

        # 自定义人格管理
        add_action = QAction("添加自定义人格…", menu)
        add_action.triggered.connect(self._on_add_custom_persona)
        menu.addAction(add_action)

        if custom_personas:
            del_menu = menu.addMenu("删除自定义人格")
            for pid, pname in custom_personas:
                del_action = QAction(pname, del_menu)
                del_action.triggered.connect(lambda checked=False, p=pid: self._on_del_custom_persona(p))
                del_menu.addAction(del_action)

        menu.addSeparator()
        quit_action = QAction("退出", menu)
        quit_action.triggered.connect(self.close)
        menu.addAction(quit_action)

        menu.exec(event.globalPos())

    def _on_add_custom_persona(self) -> None:
        """弹出对话框添加自定义人格。"""
        from PyQt6.QtWidgets import QDialog, QDialogButtonBox, QFormLayout, QLabel, QLineEdit, QTextEdit

        dlg = QDialog(self)
        dlg.setWindowTitle("添加自定义人格")
        dlg.setMinimumWidth(400)

        layout = QFormLayout(dlg)

        id_edit = QLineEdit()
        id_edit.setPlaceholderText("如：pirate、loli、gentleman（英文，唯一标识）")
        layout.addRow("人格 ID：", id_edit)

        name_edit = QLineEdit()
        name_edit.setPlaceholderText("如：海盗、萝莉、绅士")
        layout.addRow("显示名称：", name_edit)

        hint_edit = QTextEdit()
        hint_edit.setPlaceholderText(
            "描述人格的语气风格，例如：\n"
            "句尾加\"喵\"、自称\"人家\"、语气可爱活泼\n\n"
            "或：说话像海盗，自称\"本船长\"，用\"啊哈哈\"开头"
        )
        hint_edit.setMinimumHeight(80)
        layout.addRow("风格提示：", hint_edit)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(dlg.accept)
        buttons.rejected.connect(dlg.reject)
        layout.addRow(buttons)

        if dlg.exec() != QDialog.DialogCode.Accepted:
            return

        pid = id_edit.text().strip()
        name = name_edit.text().strip()
        style_hint = hint_edit.toPlainText().strip()

        if not pid or not name or not style_hint:
            from PyQt6.QtWidgets import QMessageBox
            QMessageBox.warning(self, "输入不完整", "请填写所有字段。")
            return

        try:
            from inputmethod.config import InputMethodConfig
            config = InputMethodConfig()
            if not config.add_custom_persona(pid, name, style_hint):
                from PyQt6.QtWidgets import QMessageBox
                QMessageBox.warning(self, "添加失败", f"人格 ID \"{pid}\" 已存在（与预设冲突）。")
                return
            # 添加成功后自动切换
            self._on_persona_selected(pid)
        except Exception as e:
            from PyQt6.QtWidgets import QMessageBox
            QMessageBox.warning(self, "添加失败", f"保存人格时出错：{e}")

    def _on_del_custom_persona(self, persona_id: str) -> None:
        """删除自定义人格。"""
        from PyQt6.QtWidgets import QMessageBox

        try:
            from inputmethod.config import InputMethodConfig
            config = InputMethodConfig()
            info = config.get_persona_info(persona_id)
            name = info.get("name", persona_id)
        except Exception:
            name = persona_id

        reply = QMessageBox.question(
            self, "删除自定义人格",
            f"确定要删除「{name}」人格吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        try:
            config = InputMethodConfig()
            config.remove_custom_persona(persona_id)
            # 如果删除的是当前人格，切回 cat
            if persona_id == self._persona_id:
                self._on_persona_selected("cat")
        except Exception:
            pass

    def _on_persona_selected(self, persona_id: str) -> None:
        """人格菜单选择回调。"""
        if persona_id == self._persona_id:
            return
        try:
            from inputmethod.config import InputMethodConfig
            config = InputMethodConfig()
            info = config.get_persona_info(persona_id)
            self.set_persona(persona_id, info.get("asset_dir", persona_id))
        except Exception:
            self.set_persona(persona_id)
        self.persona_changed.emit(persona_id)

    # --- 绘制 ---

    def paintEvent(self, event) -> None:  # noqa: N802
        """自绘半透明背景、状态边框，以及无 GIF 时自绘 emoji。"""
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
        """加载视觉资源：优先 PNG/GIF，否则自绘 emoji。

        图片路径：assets/pet/{persona_asset_dir}/{image}
        如果人格子目录下没有对应图片，回退到 assets/pet/{image}（兼容旧结构）。
        """
        # 清理旧资源
        if self._movie is not None:
            self._movie.stop()
            self._movie = None
        self._label.setMovie(None)
        self._label.clear()
        self._label.setPixmap(QPixmap())

        # 尝试加载状态对应的图片
        # 优先从人格子目录加载，回退到根目录（兼容旧结构）
        image_name = cfg["image"]
        persona_dir = _PET_ASSETS_ROOT / self._persona_asset_dir
        image_path = persona_dir / image_name
        if not image_path.is_file():
            # 回退到根目录
            image_path = _PET_ASSETS_ROOT / image_name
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
        self.moved.emit()
