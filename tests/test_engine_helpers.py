"""STT 引擎辅助函数与基类默认行为测试。

不依赖 funasr / faster-whisper / pyaudio，仅测试纯 Python 逻辑。
"""
from __future__ import annotations

import pytest

from inputmethod.stt.engine import (
    STTEngine,
    WhisperSTTEngine,
    FunASRSTTEngine,
    _dedup_repeated_sentences,
)


# ── _dedup_repeated_sentences 去重逻辑 ──

def test_dedup_short_text_unchanged():
    """短文本（< 4 字符）应原样返回。"""
    assert _dedup_repeated_sentences("") == ""
    assert _dedup_repeated_sentences(" hi") == " hi"
    assert _dedup_repeated_sentences("ab") == "ab"


def test_dedup_no_repetition_unchanged():
    """无重复的文本应原样返回。"""
    assert _dedup_repeated_sentences("今天天气真好") == "今天天气真好"
    assert _dedup_repeated_sentences("你好。早上好。") == "你好。早上好。"


def test_dedup_repeated_sentences_with_punctuation():
    """带标点的连续重复句子应被去重。"""
    text = "端午节快乐。端午节快乐。"
    assert _dedup_repeated_sentences(text) == "端午节快乐。"


def test_dedup_repeated_sentences_no_punctuation():
    """无标点的整体重复（2 倍）应被去重。"""
    text = "新年快乐新年快乐"
    result = _dedup_repeated_sentences(text)
    assert result == "新年快乐"


def test_dedup_double_repeated_phrase():
    """2 等分整体重复应被压缩为 1 份。"""
    text = "早安早安早安早安"  # 8 字符 → 2 份各 4 字符 "早安早安"
    assert _dedup_repeated_sentences(text) == "早安早安"


def test_dedup_preserves_trailing_punctuation():
    """去重后应保留末尾标点。"""
    text = "你好你好。"
    # stripped="你好你好" (4 char) → 2 份各 2 字符 "你好"，tail="。"
    assert _dedup_repeated_sentences(text) == "你好。"


def test_dedup_three_repeated_parts():
    """3 等分重复应被压缩。"""
    text = "是的呀是的呀是的呀"  # 9 字符 → 3 份各 3 字符 "是的呀"
    assert _dedup_repeated_sentences(text) == "是的呀"


# ── STTEngine 基类默认行为 ──

class _ConcreteEngine(STTEngine):
    """最小具体子类，用于测试基类默认行为。"""

    def start_recording(self) -> None:
        pass

    def stop_recording(self) -> None:
        pass

    def recognize(self) -> str:
        return ""


def test_base_supports_streaming_default_false():
    """基类 supports_streaming 默认应为 False。"""
    eng = _ConcreteEngine()
    assert eng.supports_streaming() is False


def test_base_recognize_partial_default_empty():
    """基类 recognize_partial 默认应返回空字符串。"""
    eng = _ConcreteEngine()
    assert eng.recognize_partial(b"fake audio") == ""


def test_base_get_recording_snapshot_no_capture():
    """无 _capture 属性时 get_recording_snapshot 应返回空数组。"""
    np = pytest.importorskip("numpy")
    eng = _ConcreteEngine()
    snapshot = eng.get_recording_snapshot()
    assert len(snapshot) == 0


def test_base_get_recording_snapshot_with_mock_capture():
    """_capture 有 get_buffer_snapshot 方法时应委托调用。"""
    np = pytest.importorskip("numpy")

    class _MockCapture:
        def get_buffer_snapshot(self):
            return np.array([1, 2, 3], dtype=np.int16)

    eng = _ConcreteEngine()
    eng._capture = _MockCapture()  # type: ignore[attr-defined]
    snapshot = eng.get_recording_snapshot()
    assert len(snapshot) == 3
    assert list(snapshot) == [1, 2, 3]


def test_base_get_recording_snapshot_capture_without_method():
    """_capture 无 get_buffer_snapshot 方法时应返回空数组。"""
    np = pytest.importorskip("numpy")

    class _BareCapture:
        pass

    eng = _ConcreteEngine()
    eng._capture = _BareCapture()  # type: ignore[attr-defined]
    snapshot = eng.get_recording_snapshot()
    assert len(snapshot) == 0


# ── FunASR 方言模型映射（无需安装 funasr 即可测试） ──

def test_funasr_dialect_model_map_keys():
    """FunASRSTTEngine._DIALECT_MODEL_MAP 应包含 6 种方言。"""
    expected = {"mandarin", "cantonese", "sichuan", "shanghai", "minnan", "hakka"}
    assert set(FunASRSTTEngine._DIALECT_MODEL_MAP.keys()) == expected


def test_funasr_dialect_model_ids_are_modelscope():
    """所有方言模型 ID 应以 iic/ 开头（ModelScope 命名空间）。"""
    for dialect, model_id in FunASRSTTEngine._DIALECT_MODEL_MAP.items():
        assert model_id.startswith("iic/"), f"{dialect} 模型 ID 应以 iic/ 开头: {model_id}"


def test_whisper_engine_requires_faster_whisper():
    """faster-whisper 未安装时 WhisperSTTEngine 构造应抛 ImportError。"""
    try:
        import faster_whisper  # noqa: F401
        pytest.skip("faster-whisper 已安装，跳过 ImportError 测试")
    except ImportError:
        with pytest.raises(ImportError, match="faster-whisper"):
            WhisperSTTEngine()


def test_funasr_engine_requires_funasr():
    """funasr 未安装时 FunASRSTTEngine 构造应抛 ImportError。"""
    try:
        import funasr  # noqa: F401
        pytest.skip("funasr 已安装，跳过 ImportError 测试")
    except ImportError:
        with pytest.raises(ImportError, match="funasr"):
            FunASRSTTEngine()
