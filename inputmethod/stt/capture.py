"""麦克风音频捕获模块。

基于 pyaudio 采集麦克风音频到内存缓冲区 (numpy array)，
支持静默检测自动停止。

实时转写支持：通过 on_chunk 回调通知调用方有新音频块到达，
调用方可定期对 buffer 做部分识别实现"伪流式"转写。
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Callable

import numpy as np

logger = logging.getLogger("inputmethod.stt.capture")

# 可选依赖：pyaudio
try:
    import pyaudio as _pyaudio
    _HAS_PYAUDIO = True
except ImportError:
    _pyaudio = None  # type: ignore[assignment]
    _HAS_PYAUDIO = False


class AudioCapture:
    """麦克风音频捕获。

    采样格式: 16000Hz，单声道，16-bit PCM。
    支持静默检测: 检测到语音后，连续静默超过指定秒数自动停止。

    实时转写：通过 on_chunk 回调通知新音频块到达，调用方可定期
    读取 buffer 做部分识别。
    """

    SAMPLE_RATE = 16000
    CHANNELS = 1
    CHUNK = 1024  # 每次读取的帧数

    def __init__(
        self,
        silence_duration: float = 2.0,
        silence_threshold: int = 500,
        on_chunk: Callable[[np.ndarray], None] | None = None,
    ):
        if not _HAS_PYAUDIO:
            raise ImportError(
                "pyaudio 未安装，无法捕获麦克风音频。"
                "请执行 `pip install pyaudio` 或 "
                "`pip install -e .[inputmethod]` 安装后重试。"
            )
        self.silence_duration = silence_duration
        # 静默振幅阈值 (int16 绝对值)，低于此值视为静默
        self.silence_threshold = silence_threshold
        # 实时转写回调：每读到一块音频就调用
        self._on_chunk = on_chunk
        self._format = _pyaudio.paInt16
        self._buffer: list[np.ndarray] = []
        self._recording = False
        self._thread: threading.Thread | None = None
        self._audio_interface = None
        self._stream = None

    def start(self) -> None:
        """开始捕获音频（后台线程异步采集）。"""
        self._buffer = []
        self._recording = True
        self._thread = threading.Thread(target=self._capture_loop, daemon=True)
        self._thread.start()

    def stop(self) -> np.ndarray:
        """停止捕获并返回音频数据 (int16 numpy array)。

        若缓冲区为空则返回空数组。
        """
        self._recording = False
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        if not self._buffer:
            return np.array([], dtype=np.int16)
        return np.concatenate(self._buffer)

    def get_buffer_snapshot(self) -> np.ndarray:
        """获取当前 buffer 的快照（用于实时转写部分识别）。

        线程安全：通过 list 浅拷贝避免并发修改。
        返回当前已录制的完整音频（int16 numpy array）。
        """
        if not self._buffer:
            return np.array([], dtype=np.int16)
        # 浅拷贝 list 避免迭代时被修改
        snapshot = list(self._buffer)
        return np.concatenate(snapshot)

    def _capture_loop(self) -> None:
        """后台采集循环。"""
        try:
            self._audio_interface = _pyaudio.PyAudio()
            self._stream = self._audio_interface.open(
                format=self._format,
                channels=self.CHANNELS,
                rate=self.SAMPLE_RATE,
                input=True,
                frames_per_buffer=self.CHUNK,
            )

            has_speech = False  # 是否已检测到语音
            silence_start: float | None = None  # 静默开始时间

            while self._recording:
                try:
                    data = self._stream.read(self.CHUNK, exception_on_overflow=False)
                except Exception as e:
                    logger.warning("读取音频数据失败: %s", e)
                    break

                chunk = np.frombuffer(data, dtype=np.int16)
                self._buffer.append(chunk)

                # 实时转写回调：通知调用方有新音频
                if self._on_chunk is not None:
                    try:
                        self._on_chunk(chunk)
                    except Exception as e:
                        logger.debug("on_chunk 回调异常: %s", e)

                # 静默检测：仅在检测到语音后启用，避免用户尚未开口即停止
                amplitude = int(np.abs(chunk).max())
                if amplitude >= self.silence_threshold:
                    has_speech = True
                    silence_start = None
                elif has_speech:
                    if silence_start is None:
                        silence_start = time.monotonic()
                    elif time.monotonic() - silence_start >= self.silence_duration:
                        logger.info(
                            "检测到连续静默 %.1f 秒，自动停止录音",
                            self.silence_duration,
                        )
                        self._recording = False
                        break
        finally:
            self._cleanup()

    def _cleanup(self) -> None:
        """清理音频资源。"""
        if self._stream is not None:
            try:
                self._stream.stop_stream()
                self._stream.close()
            except Exception:
                pass
            self._stream = None
        if self._audio_interface is not None:
            try:
                self._audio_interface.terminate()
            except Exception:
                pass
            self._audio_interface = None
