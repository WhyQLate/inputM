"""全局快捷键管理器 — 基于 Windows API RegisterHotKey。

使用 RegisterHotKey + PyQt6 QAbstractNativeEventFilter 实现全局快捷键，
比 keyboard 库更可靠，且与 PyQt6 事件循环完全兼容。

仅支持 Windows。其他平台降级为 keyboard 库（如可用）。
"""
from __future__ import annotations

import ctypes
import logging
import platform
from ctypes import wintypes
from typing import Callable

logger = logging.getLogger(__name__)

_IS_WINDOWS = platform.system() == "Windows"

# Windows API 常量
_MOD_ALT = 0x0001
_MOD_CONTROL = 0x0002
_MOD_SHIFT = 0x0004
_MOD_WIN = 0x0008
_WM_HOTKEY = 0x0312

# 修饰键映射
_KEY_MODIFIERS = {
    "ctrl": _MOD_CONTROL,
    "control": _MOD_CONTROL,
    "alt": _MOD_ALT,
    "shift": _MOD_SHIFT,
    "win": _MOD_WIN,
}

# 虚拟键码映射
_VK_CODES = {
    "a": 0x41, "b": 0x42, "c": 0x43, "d": 0x44, "e": 0x45,
    "f": 0x46, "g": 0x47, "h": 0x48, "i": 0x49, "j": 0x4A,
    "k": 0x4B, "l": 0x4C, "m": 0x4D, "n": 0x4E, "o": 0x4F,
    "p": 0x50, "q": 0x51, "r": 0x52, "s": 0x53, "t": 0x54,
    "u": 0x55, "v": 0x56, "w": 0x57, "x": 0x58, "y": 0x59,
    "z": 0x5A,
    "0": 0x30, "1": 0x31, "2": 0x32, "3": 0x33, "4": 0x34,
    "5": 0x35, "6": 0x36, "7": 0x37, "8": 0x38, "9": 0x39,
    "space": 0x20, "enter": 0x0D, "tab": 0x09, "esc": 0x1B,
    "f1": 0x70, "f2": 0x71, "f3": 0x72, "f4": 0x73,
    "f5": 0x74, "f6": 0x75, "f7": 0x76, "f8": 0x77,
    "f9": 0x78, "f10": 0x79, "f11": 0x7A, "f12": 0x7B,
}


def _parse_hotkey(hotkey_str: str) -> tuple[int, int]:
    """解析快捷键字符串，返回 (modifiers, vk_code)。

    Args:
        hotkey_str: 快捷键描述，如 "ctrl+alt+v"。

    Returns:
        (modifiers_flags, virtual_key_code) 元组。

    Raises:
        ValueError: 解析失败时。
    """
    parts = hotkey_str.lower().split("+")
    modifiers = 0
    vk_code = 0
    for part in parts:
        part = part.strip()
        if part in _KEY_MODIFIERS:
            modifiers |= _KEY_MODIFIERS[part]
        elif part in _VK_CODES:
            vk_code = _VK_CODES[part]
        else:
            raise ValueError(f"未知按键: {part}")
    if vk_code == 0:
        raise ValueError(f"快捷键缺少主键: {hotkey_str}")
    return modifiers, vk_code


# Windows API 函数声明
if _IS_WINDOWS:
    _user32 = ctypes.windll.user32
    _user32.RegisterHotKey.argtypes = [wintypes.HWND, wintypes.INT, wintypes.UINT, wintypes.UINT]
    _user32.RegisterHotKey.restype = wintypes.BOOL
    _user32.UnregisterHotKey.argtypes = [wintypes.HWND, wintypes.INT]
    _user32.UnregisterHotKey.restype = wintypes.BOOL


class _WinHotkeyEventFilter:
    """PyQt6 native event filter — 捕获 WM_HOTKEY 消息。

    通过 QAbstractNativeEventFilter 安装到 QApplication，
    当 WM_HOTKEY 消息到达时调用对应回调。
    """

    def __init__(self):
        self._callbacks: dict[int, Callable[[], None]] = {}
        self._filter = None  # QAbstractNativeEventFilter 实例

    def install(self, qt_app):
        """安装到 QApplication。"""
        from PyQt6.QtCore import QAbstractNativeEventFilter

        filter_self = self

        class _Filter(QAbstractNativeEventFilter):
            def nativeEventFilter(self, eventType, message):
                if eventType == b"windows_generic_MSG":
                    msg = wintypes.MSG.from_address(int(message))
                    if msg.message == _WM_HOTKEY:
                        hotkey_id = int(msg.wParam)
                        cb = filter_self._callbacks.get(hotkey_id)
                        if cb:
                            cb()
                            return True, 0
                return False, 0

        self._filter = _Filter()
        qt_app.installNativeEventFilter(self._filter)

    def register(self, hotkey_id: int, callback: Callable[[], None]):
        self._callbacks[hotkey_id] = callback

    def unregister(self, hotkey_id: int):
        self._callbacks.pop(hotkey_id, None)


class HotkeyManager:
    """系统级全局快捷键管理器。

    在 Windows 上使用 RegisterHotKey API，在其他平台上降级为 keyboard 库。
    """

    def __init__(self) -> None:
        self._available = _IS_WINDOWS
        self._next_id = 1
        # hotkey_str -> (id, callback)
        self._registered: dict[str, tuple[int, Callable[[], None]]] = {}
        self._win_filter: _WinHotkeyEventFilter | None = None
        self._qt_app = None

        if not self._available:
            # 非 Windows 平台尝试 keyboard 库
            try:
                import keyboard  # noqa: F401
                self._available = True
                self._keyboard = keyboard
            except ImportError:
                logger.warning("非 Windows 平台且 keyboard 未安装，全局快捷键不可用")

    @property
    def available(self) -> bool:
        return self._available

    def install(self, qt_app):
        """安装到 QApplication（Windows API 模式必需）。

        Args:
            qt_app: QApplication 实例。
        """
        self._qt_app = qt_app
        if _IS_WINDOWS:
            self._win_filter = _WinHotkeyEventFilter()
            self._win_filter.install(qt_app)

    def register(
        self,
        hotkey: str,
        callback: Callable[[], None],
        trigger: str = "press",
    ) -> bool:
        """注册全局快捷键。

        Args:
            hotkey: 快捷键描述，如 "ctrl+alt+v"。
            callback: 触发时执行的回调。
            trigger: 触发模式（Windows API 模式仅支持 "press"）。

        Returns:
            是否成功注册。
        """
        if not self._available:
            logger.error("快捷键管理器不可用，无法注册: %s", hotkey)
            return False

        if hotkey in self._registered:
            logger.warning("快捷键已注册: %s", hotkey)
            return False

        if _IS_WINDOWS:
            return self._register_win(hotkey, callback)
        else:
            return self._register_keyboard(hotkey, callback, trigger)

    def _register_win(self, hotkey: str, callback: Callable[[], None]) -> bool:
        """Windows API 模式注册。"""
        try:
            modifiers, vk_code = _parse_hotkey(hotkey)
        except ValueError as e:
            logger.error("快捷键解析失败: %s, 错误: %s", hotkey, e)
            return False

        hotkey_id = self._next_id
        self._next_id += 1

        if not _user32.RegisterHotKey(None, hotkey_id, modifiers, vk_code):
            logger.error("RegisterHotKey 失败: %s (可能被其他程序占用)", hotkey)
            return False

        self._registered[hotkey] = (hotkey_id, callback)
        if self._win_filter:
            self._win_filter.register(hotkey_id, callback)

        logger.info("已注册快捷键: %s (id=%d)", hotkey, hotkey_id)
        return True

    def _register_keyboard(
        self, hotkey: str, callback: Callable[[], None], trigger: str
    ) -> bool:
        """keyboard 库模式注册（非 Windows 平台）。"""
        try:
            handle = self._keyboard.add_hotkey(hotkey, callback, suppress=False)
        except Exception as e:
            logger.error("注册快捷键失败: %s, 错误: %s", hotkey, e)
            return False
        self._registered[hotkey] = (handle, callback)
        logger.info("已注册快捷键: %s", hotkey)
        return True

    def unregister(self, hotkey: str) -> bool:
        """注销指定快捷键。"""
        if hotkey not in self._registered:
            return False

        entry = self._registered.pop(hotkey)
        if _IS_WINDOWS:
            hotkey_id = entry[0]
            _user32.UnregisterHotKey(None, hotkey_id)
            if self._win_filter:
                self._win_filter.unregister(hotkey_id)
        else:
            handle = entry[0]
            try:
                self._keyboard.remove_hotkey(handle)
            except Exception:
                pass

        logger.info("已注销快捷键: %s", hotkey)
        return True

    def unregister_all(self) -> None:
        """注销所有已注册的快捷键。"""
        for hotkey in list(self._registered.keys()):
            self.unregister(hotkey)

    def is_registered(self, hotkey: str) -> bool:
        return hotkey in self._registered

    def list_registered(self) -> list[str]:
        return list(self._registered.keys())
