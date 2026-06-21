"""麦克风音频捕获模块。

基于 pyaudio 采集麦克风音频到内存缓冲区 (numpy array)，
支持静默检测自动停止。
"""
from __future__ import annotations

import logging
import threading
import time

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
    """

    SAMPLE_RATE = 16000
    CHANNELS = 1
    CHUNK = 1024  # 每次读取的帧数

    def __init__(
        self,
        silence_duration: float = 2.0,
        silence_threshold: int = 500,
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
