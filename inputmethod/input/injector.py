"""文本注入器 — 将文本注入到当前焦点窗口的输入框。

实现方式：将文本复制到剪贴板（pyperclip），然后模拟 Ctrl+V 粘贴。
长文本会分段注入，避免剪贴板或目标窗口处理超长内容时出错。
"""
from __future__ import annotations

import asyncio
import logging
import time

# 尝试导入 pyperclip，不可用时给出明确提示
try:
    import pyperclip

    _PYPERCLIP_AVAILABLE = True
except ImportError:  # pragma: no cover - 依赖缺失时的兜底
    pyperclip = None  # type: ignore[assignment]
    _PYPERCLIP_AVAILABLE = False

# 尝试导入 keyboard，不可用时给出明确提示
try:
    import keyboard

    _KEYBOARD_AVAILABLE = True
except ImportError:  # pragma: no cover - 依赖缺失时的兜底
    keyboard = None  # type: ignore[assignment]
    _KEYBOARD_AVAILABLE = False

logger = logging.getLogger(__name__)

# 长文本分段阈值与段间间隔
_MAX_SEGMENT_LENGTH = 500
_SEGMENT_INTERVAL_MS = 50


class TextInjector:
    """将文本注入到当前焦点窗口的输入框。

    通过剪贴板中转 + 模拟 Ctrl+V 粘贴实现，兼容绝大多数 GUI 应用。
    长文本（超过 500 字符）会自动分段注入，每段之间间隔 50ms。
    """

    def __init__(self, segment_length: int = _MAX_SEGMENT_LENGTH,
                 segment_interval_ms: int = _SEGMENT_INTERVAL_MS) -> None:
        """初始化文本注入器。

        Args:
            segment_length: 单段最大字符数，超过此长度将分段注入。
            segment_interval_ms: 段与段之间的间隔时间（毫秒）。
        """
        if not _PYPERCLIP_AVAILABLE:
            logger.warning(
                "pyperclip 未安装，文本注入功能不可用。"
                "请安装依赖：pip install pyperclip"
            )
        if not _KEYBOARD_AVAILABLE:
            logger.warning(
                "keyboard 未安装，文本注入功能不可用。"
                "请安装依赖：pip install keyboard"
            )

        self._segment_length = max(1, int(segment_length))
        self._segment_interval_ms = max(0, int(segment_interval_ms))

    @property
    def available(self) -> bool:
        """注入器是否可用（依赖均已安装）。"""
        return _PYPERCLIP_AVAILABLE and _KEYBOARD_AVAILABLE

    def inject(self, text: str) -> bool:
        """同步注入文本到当前焦点窗口。

        Args:
            text: 待注入的文本。

        Returns:
            是否成功注入。依赖缺失或注入失败时返回 False。
        """
        if not self.available:
            logger.error("文本注入依赖不可用，无法注入文本")
            return False

        if not text:
            return True

        try:
            for index, segment in enumerate(self._split_text(text)):
                if index > 0 and self._segment_interval_ms > 0:
                    # 同步等待段间间隔
                    time.sleep(self._segment_interval_ms / 1000.0)
                if not self._paste_segment(segment):
                    return False
            return True
        except Exception as e:  # noqa: BLE001 - 注入失败需向上层反馈
            logger.error("文本注入失败: %s", e)
            return False

    async def inject_async(self, text: str) -> bool:
        """异步注入文本到当前焦点窗口。

        在 asyncio 环境中使用，段间等待通过 asyncio.sleep 实现，
        不会阻塞事件循环。

        Args:
            text: 待注入的文本。

        Returns:
            是否成功注入。
        """
        if not self.available:
            logger.error("文本注入依赖不可用，无法注入文本")
            return False

        if not text:
            return True

        try:
            for index, segment in enumerate(self._split_text(text)):
                if index > 0 and self._segment_interval_ms > 0:
                    await asyncio.sleep(self._segment_interval_ms / 1000.0)
                # 剪贴板写入与按键模拟为阻塞调用，丢到线程池执行
                # 以避免阻塞事件循环
                success = await asyncio.to_thread(self._paste_segment, segment)
                if not success:
                    return False
            return True
        except Exception as e:  # noqa: BLE001 - 注入失败需向上层反馈
            logger.error("异步文本注入失败: %s", e)
            return False

    def _split_text(self, text: str) -> list[str]:
        """按段长度切分文本。

        Args:
            text: 原始文本。

        Returns:
            切分后的文本段列表。
        """
        if len(text) <= self._segment_length:
            return [text]
        return [
            text[i:i + self._segment_length]
            for i in range(0, len(text), self._segment_length)
        ]

    def _paste_segment(self, segment: str) -> bool:
        """将单段文本写入剪贴板并模拟 Ctrl+V 粘贴。

        Args:
            segment: 单段文本。

        Returns:
            是否成功粘贴。
        """
        try:
            pyperclip.copy(segment)
        except Exception as e:  # noqa: BLE001 - 剪贴板写入失败需向上层反馈
            logger.error("写入剪贴板失败: %s", e)
            return False

        try:
            # 模拟 Ctrl+V 粘贴
            keyboard.send("ctrl+v")
        except Exception as e:  # noqa: BLE001 - 按键模拟失败需向上层反馈
            logger.error("模拟 Ctrl+V 粘贴失败: %s", e)
            return False

        return True
