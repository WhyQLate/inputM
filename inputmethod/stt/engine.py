"""STT 语音识别引擎。

提供 STT 引擎抽象基类及基于 faster-whisper / FunASR 的实现。
"""
from __future__ import annotations

import logging
import tempfile
import threading
import wave
from abc import ABC, abstractmethod
from importlib.util import find_spec
from pathlib import Path

from inputmethod.config import InputMethodConfig

logger = logging.getLogger("inputmethod.stt")


def _dedup_repeated_sentences(text: str) -> str:
    """去除连续重复的句子或整体重复。

    FunASR 在某些情况下会将同一段语音识别成重复的文本：
    - 有标点时："端午节快乐。端午节快乐。" → "端午节快乐。"
    - 无标点时："新年快乐新年快乐。" → "新年快乐。"
    仅处理完全重复的情况，不影响正常的重复内容。
    """
    if not text or len(text) < 4:
        return text
    import re

    # 1. 按标点分段，去除连续重复的句子
    parts = re.split(r"([。！？\.\!\?])", text)
    sentences = []
    i = 0
    while i < len(parts):
        s = parts[i]
        punct = parts[i + 1] if i + 1 < len(parts) else ""
        if s or punct:
            sentences.append(s + punct)
        i += 2
    if sentences:
        deduped = [sentences[0]]
        for s in sentences[1:]:
            if s != deduped[-1]:
                deduped.append(s)
        text = "".join(deduped)

    # 2. 整体重复检测（无标点时）：去掉末尾标点后检查是否由子串重复组成
    stripped = re.sub(r"[。！？\.\!\?]+$", "", text)
    tail = text[len(stripped):]  # 保留末尾标点
    n = len(stripped)
    if n >= 4:
        for parts_count in (2, 3):
            if n % parts_count == 0:
                part_len = n // parts_count
                part = stripped[:part_len]
                if stripped == part * parts_count:
                    return part + tail
    return text

# 可选依赖：faster-whisper（numpy 为其依赖，一并导入）
try:
    from faster_whisper import WhisperModel as _WhisperModel
    import numpy as _np
    _HAS_FASTER_WHISPER = True
except ImportError:
    _WhisperModel = None  # type: ignore[assignment]
    _np = None  # type: ignore[assignment]
    _HAS_FASTER_WHISPER = False

# 可选依赖：FunASR
# 仅用 find_spec 探测是否安装，真正的 import 延迟到 _ensure_model() 内，
# 避免模块加载阶段即拉起 funasr（及其重型依赖 torch）。
_HAS_FUNASR = find_spec("funasr") is not None


class STTEngine(ABC):
    """STT 引擎抽象基类。

    子类需实现录音控制与文本识别方法。
    典型流程: start_recording() → stop_recording() → recognize()

    流式识别（可选）：子类可覆盖 recognize_partial() 实现增量识别，
    用于实时转写场景。默认实现返回空字符串（不支持流式）。
    """

    @abstractmethod
    def start_recording(self) -> None:
        """开始录音。"""

    @abstractmethod
    def stop_recording(self) -> None:
        """停止录音。"""

    @abstractmethod
    def recognize(self) -> str:
        """识别已录制的音频，返回文本字符串。"""

    def preload(self) -> None:
        """预加载模型（在应用启动时调用，避免首次录音卡顿）。

        默认空实现，子类按需覆盖。
        """
        pass

    def supports_streaming(self) -> bool:
        """是否支持流式识别（实时转写）。

        子类如覆盖 recognize_partial() 应返回 True。
        默认 False。
        """
        return False

    def recognize_partial(self, audio_buffer) -> str:
        """对已录制的音频缓冲做部分识别（用于实时转写）。

        在录音过程中被定时调用，返回当前已识别的文本。
        子类可基于 buffer snapshot 做增量识别或全量重新识别。

        Args:
            audio_buffer: 已录制的音频数据（int16 numpy array 或 bytes）。

        Returns:
            部分识别的文本。不支持流式时返回空字符串。
        """
        return ""

    def get_recording_snapshot(self):
        """获取当前录音 buffer 的快照（用于实时转写部分识别）。

        在录音过程中调用，返回当前已采集的音频数据。
        录音未开始或已停止时返回空数组。

        默认实现访问 self._capture（AudioCapture 实例）。
        子类如使用不同的录音方式需覆盖此方法。
        """
        capture = getattr(self, "_capture", None)
        if capture is None:
            import numpy as np
            return np.array([], dtype=np.int16)
        # AudioCapture.get_buffer_snapshot 是线程安全的
        if hasattr(capture, "get_buffer_snapshot"):
            return capture.get_buffer_snapshot()
        import numpy as np
        return np.array([], dtype=np.int16)


class WhisperSTTEngine(STTEngine):
    """基于 faster-whisper 的 STT 引擎。

    配置参数从 InputMethodConfig 获取:
        - stt_model: 模型大小 (tiny/base/small/medium)
        - stt_language: 识别语言 (如 zh、en)
        - stt_device: 设备 (auto/cpu/cuda)
        - stt_compute_type: 计算类型 (int8/float16/float32)
        - silence_duration: 静默自动停止秒数
    """

    def __init__(self, config: InputMethodConfig | None = None):
        if not _HAS_FASTER_WHISPER:
            raise ImportError(
                "faster-whisper 未安装，无法使用 WhisperSTTEngine。"
                "请执行 `pip install faster-whisper` 或 "
                "`pip install -e .[inputmethod]` 安装后重试。"
            )
        self._config = config or InputMethodConfig()
        self._model: _WhisperModel | None = None
        self._capture = None  # AudioCapture 实例
        self._audio = None    # 录制的音频数据 (int16 numpy array)

    def _ensure_model(self) -> _WhisperModel:
        """延迟加载模型，避免导入时即加载。"""
        if self._model is None:
            logger.info(
                "加载 Whisper 模型: model=%s device=%s compute_type=%s",
                self._config.stt_model,
                self._config.stt_device,
                self._config.stt_compute_type,
            )
            self._model = _WhisperModel(
                self._config.stt_model,
                device=self._config.stt_device,
                compute_type=self._config.stt_compute_type,
            )
        return self._model

    def preload(self) -> None:
        """预加载 Whisper 模型。"""
        self._ensure_model()

    def start_recording(self) -> None:
        """开始录音（内部使用 AudioCapture 采集麦克风）。"""
        # 延迟导入，避免 pyaudio 不可用时影响模块加载
        from inputmethod.stt.capture import AudioCapture

        self._audio = None
        self._capture = AudioCapture(
            silence_duration=self._config.silence_duration,
        )
        self._capture.start()

    def stop_recording(self) -> None:
        """停止录音，缓存音频数据。"""
        if self._capture is None:
            return
        self._audio = self._capture.stop()
        self._capture = None

    def recognize(self) -> str:
        """识别已录制的音频，返回文本。"""
        if self._audio is None or len(self._audio) == 0:
            logger.warning("没有可识别的音频数据")
            return ""

        # faster-whisper 需要 float32 范围 [-1, 1] 的音频
        audio_float32 = self._audio.astype(_np.float32) / 32768.0

        model = self._ensure_model()
        segments, _info = model.transcribe(
            audio_float32,
            language=self._config.stt_language,
        )
        text = "".join(segment.text for segment in segments).strip()
        logger.info("STT 识别结果: %s", text)
        return text


class FunASRSTTEngine(STTEngine):
    """基于 FunASR（Paraformer）的 STT 引擎。

    中文识别效果优于 Whisper，支持 VAD 分段和标点恢复。
    使用 paraformer-zh 模型，配合 fsmn-vad 和 ct-punc。

    配置参数从 InputMethodConfig 获取:
        - stt_model: FunASR 模型名 (paraformer-zh / sensevoice / fun-asr-nano)
        - stt_language: 识别语言 (zh / en / auto)
        - stt_device: 设备 (auto/cpu/cuda)
        - silence_duration: 静默自动停止秒数
    """

    def __init__(self, config: InputMethodConfig | None = None):
        if not _HAS_FUNASR:
            raise ImportError(
                "funasr 未安装，无法使用 FunASRSTTEngine。"
                "请执行 `pip install funasr` 安装后重试。"
            )
        self._config = config or InputMethodConfig()
        self._model = None
        self._capture = None
        self._audio = None  # int16 numpy array
        self._model_lock = threading.Lock()  # 保护模型加载，避免重复加载

    # 方言 → FunASR 模型 ID 映射
    # 普通话使用 paraformer-zh（seaco_paraformer），方言使用对应的方言模型
    _DIALECT_MODEL_MAP = {
        "mandarin": "iic/speech_seaco_paraformer_large_asr_nat-zh-cn-16k-common-vocab8404-pytorch",
        "cantonese": "iic/speech_seaco_paraformer_large_asr_cantonese-chs-16k-common-vocab8404-pytorch",
        "sichuan": "iic/speech_seaco_paraformer_large_asr_zh-cn-sichuan-16k-common-vocab8404-pytorch",
        "shanghai": "iic/speech_seaco_paraformer_large_asr_zh-cn-shanghai-16k-common-vocab8404-pytorch",
        "minnan": "iic/speech_seaco_paraformer_large_asr_zh-cn-minnan-16k-common-vocab8404-pytorch",
        "hakka": "iic/speech_seaco_paraformer_large_asr_zh-cn-hakka-16k-common-vocab8404-pytorch",
    }

    def _ensure_model(self):
        """延迟加载 FunASR 模型（线程安全）。

        注意：不启用 VAD（vad_model）。输入法场景录音很短（几秒到十几秒），
        AudioCapture 已有静默检测自动停止，VAD 分段反而会导致重复识别
        （如"端午节快乐"被识别成"端午节快乐。端午节快乐。"）。
        保留 punc_model 用于标点恢复。

        方言支持：通过 stt_dialect 配置项加载对应方言模型，
        普通话（mandarin）使用 paraformer-zh，其他方言使用专用模型。

        线程安全：如果预加载（preload）正在进行，recognize() 调用会在此等待，
        预加载完成后直接返回已加载的模型，避免重复加载两个模型实例。
        """
        with self._model_lock:
            if self._model is None:
                import os
                from pathlib import Path

                # 延迟导入 funasr，避免模块加载阶段即拉起重型依赖
                from funasr import AutoModel as _FunASRModel

                model_name = self._config.stt_model or "paraformer-zh"
                # FunASR 默认模型映射：如果 stt_model 是 whisper 的模型名，映射到 FunASR
                whisper_to_funasr = {
                    "tiny": "paraformer-zh",
                    "base": "paraformer-zh",
                    "small": "paraformer-zh",
                    "medium": "paraformer-zh",
                    "large": "paraformer-zh",
                }
                if model_name in whisper_to_funasr:
                    model_name = whisper_to_funasr[model_name]

                # 方言模型覆盖：非 mandarin 方言时，覆盖 model_name 和 local_model_map
                dialect = getattr(self._config, "stt_dialect", "mandarin").lower()
                dialect_model_id = self._DIALECT_MODEL_MAP.get(dialect)
                if dialect != "mandarin" and dialect_model_id:
                    logger.info("启用方言识别: %s → %s", dialect, dialect_model_id)
                    model_name = dialect_model_id
                    local_model_map = {dialect_model_id: dialect_model_id}
                else:
                    # 普通话：paraformer-zh 别名对应的完整模型 ID
                    local_model_map = {
                        "paraformer-zh": self._DIALECT_MODEL_MAP["mandarin"],
                    }

                logger.info("加载 FunASR 模型: %s (device=%s, dialect=%s)",
                            model_name, self._config.stt_device, dialect)

                model_kwargs = {
                    "disable_update": True,  # 跳过更新检查，加速加载
                }

                # 尝试找到本地缓存的模型路径
                local_path = None
                if model_name in local_model_map:
                    cache_dir = Path(
                        os.environ.get("MODELSCOPE_CACHE",
                                       str(Path.home() / ".cache" / "modelscope" / "hub" / "models"))
                    )
                    local_model_dir = cache_dir / local_model_map[model_name]
                    if local_model_dir.exists():
                        local_path = str(local_model_dir)
                        logger.info("使用本地缓存的 FunASR 模型: %s", local_path)

                if local_path:
                    # 使用本地路径，完全避免联网
                    model_kwargs["model"] = local_path
                    # 设备设置
                    device = self._config.stt_device
                    if device and device != "auto":
                        model_kwargs["device"] = device
                else:
                    # 回退到在线下载
                    model_kwargs["model"] = model_name
                    device = self._config.stt_device
                    if device and device != "auto":
                        model_kwargs["device"] = device

                self._model = _FunASRModel(**model_kwargs)
            return self._model

    def preload(self) -> None:
        """预加载 FunASR 模型（在应用启动时调用）。"""
        self._ensure_model()

    def start_recording(self) -> None:
        """开始录音（内部使用 AudioCapture 采集麦克风）。"""
        from inputmethod.stt.capture import AudioCapture

        self._audio = None
        self._capture = AudioCapture(
            silence_duration=self._config.silence_duration,
        )
        self._capture.start()

    def stop_recording(self) -> None:
        """停止录音，缓存音频数据。"""
        if self._capture is None:
            return
        self._audio = self._capture.stop()
        self._capture = None

    def recognize(self) -> str:
        """识别已录制的音频，返回文本。

        FunASR 需要音频文件路径，因此先将录制的音频写入临时 WAV 文件。
        """
        if self._audio is None or len(self._audio) == 0:
            logger.warning("没有可识别的音频数据")
            return ""

        # FunASR 的 generate 需要文件路径，写入临时 WAV
        import numpy as np

        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                suffix=".wav", delete=False, dir=str(Path(tempfile.gettempdir()))
            ) as f:
                tmp_path = f.name

            with wave.open(tmp_path, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)  # int16 = 2 bytes
                wf.setframerate(16000)
                wf.writeframes(self._audio.tobytes())

            model = self._ensure_model()

            # 调用 FunASR 识别
            result = model.generate(
                input=tmp_path,
                batch_size_s=300,
            )

            # 提取文本：直接用 text 字段（已含标点），不拼接 sentence_info
            # （sentence_info 在启用 VAD 时会按分段拼接，可能导致重复）
            text = ""
            if result and len(result) > 0:
                text = result[0].get("text", "").strip()

            # 去重：处理可能的连续重复句子（如"端午节快乐。端午节快乐。"）
            text = _dedup_repeated_sentences(text)

            logger.info("FunASR 识别结果: %s", text)
            return text

        except Exception as e:
            logger.error("FunASR 识别失败: %s", e)
            return ""
        finally:
            # 清理临时文件
            if tmp_path and Path(tmp_path).exists():
                try:
                    Path(tmp_path).unlink()
                except Exception:
                    pass

    def supports_streaming(self) -> bool:
        """FunASR 支持伪流式（基于 buffer snapshot 重新识别）。"""
        return True

    def recognize_partial(self, audio_buffer) -> str:
        """对已录制的音频缓冲做部分识别（伪流式）。

        FunASR 没有真正的流式接口，这里通过将当前 buffer 写入临时 WAV
        再调用 generate 实现伪流式。每次调用都是全量识别，性能开销较大，
        建议调用方控制频率（如每 1.5 秒一次）。

        Args:
            audio_buffer: int16 numpy array，已录制的音频数据。

        Returns:
            部分识别的文本。失败时返回空字符串。
        """
        if audio_buffer is None or len(audio_buffer) == 0:
            return ""

        # 短音频跳过（少于 0.5 秒不识别）
        if len(audio_buffer) < 8000:
            return ""

        import numpy as np

        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                suffix=".wav", delete=False, dir=str(Path(tempfile.gettempdir()))
            ) as f:
                tmp_path = f.name

            with wave.open(tmp_path, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(16000)
                wf.writeframes(audio_buffer.tobytes())

            model = self._ensure_model()
            result = model.generate(
                input=tmp_path,
                batch_size_s=300,
            )
            text = ""
            if result and len(result) > 0:
                text = result[0].get("text", "").strip()
            text = _dedup_repeated_sentences(text)
            return text
        except Exception as e:
            logger.debug("FunASR 部分识别失败: %s", e)
            return ""
        finally:
            if tmp_path and Path(tmp_path).exists():
                try:
                    Path(tmp_path).unlink()
                except Exception:
                    pass


def create_stt_engine(config: InputMethodConfig | None = None) -> STTEngine:
    """根据配置创建 STT 引擎实例。

    优先级：
    1. 如果配置了 STT_ENGINE=funasr 且 funasr 已安装 → FunASRSTTEngine
    2. 如果配置了 STT_ENGINE=whisper 且 faster-whisper 已安装 → WhisperSTTEngine
    3. 自动检测：优先 funasr，回退 whisper

    Args:
        config: 输入法配置，如果为 None 则使用默认配置

    Returns:
        STTEngine 实例

    Raises:
        ImportError: 如果没有可用的 STT 引擎
    """
    cfg = config or InputMethodConfig()
    engine_pref = getattr(cfg, "stt_engine", "auto").lower()

    if engine_pref == "funasr" and _HAS_FUNASR:
        logger.info("使用 FunASR STT 引擎")
        return FunASRSTTEngine(cfg)
    elif engine_pref == "whisper" and _HAS_FASTER_WHISPER:
        logger.info("使用 Whisper STT 引擎")
        return WhisperSTTEngine(cfg)
    elif engine_pref == "auto":
        # 自动检测：优先 FunASR（中文效果更好）
        if _HAS_FUNASR:
            logger.info("自动选择 FunASR STT 引擎")
            return FunASRSTTEngine(cfg)
        elif _HAS_FASTER_WHISPER:
            logger.info("自动选择 Whisper STT 引擎")
            return WhisperSTTEngine(cfg)

    # 引擎不可用
    available = []
    if _HAS_FUNASR:
        available.append("funasr")
    if _HAS_FASTER_WHISPER:
        available.append("whisper")
    raise ImportError(
        f"没有可用的 STT 引擎（偏好: {engine_pref}，已安装: {available or '无'}）。"
        "请执行 `pip install funasr` 或 `pip install faster-whisper`。"
    )
