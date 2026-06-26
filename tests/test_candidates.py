"""CandidateGenerator 候选生成测试（使用 Mock LLM，不依赖真实网络）。"""
from __future__ import annotations

import pytest

from inputmethod.agent.candidates import (
    Candidate,
    CandidateGenerator,
    _llm_says_cannot,
    _agent_says_cannot,
)
from inputmethod.config import InputMethodConfig
from evomap.adapters.llm_adapter import LLMError


class _MockLLM:
    """模拟 LLMAdapter，可预设 chat_single / chat_single_stream 的返回值。"""

    def __init__(
        self,
        single_reply: str = "补正后的文本",
        stream_chunks: list[str] | None = None,
        raise_error: Exception | None = None,
    ):
        self._single_reply = single_reply
        self._stream_chunks = stream_chunks or ["补正", "后的", "文本"]
        self._raise_error = raise_error
        self.calls: list[dict] = []

    async def chat_single(self, prompt: str, **kwargs) -> str:
        self.calls.append({"method": "chat_single", "prompt": prompt, **kwargs})
        if self._raise_error:
            raise self._raise_error
        return self._single_reply

    async def chat_single_stream(self, prompt: str, **kwargs):
        if self._raise_error:
            raise self._raise_error
        for chunk in self._stream_chunks:
            yield chunk


@pytest.fixture
def config(env_clean, tmp_config_dir):
    return InputMethodConfig(config_dir=tmp_config_dir)


@pytest.fixture
def generator(config):
    """CandidateGenerator with mock LLM，不接 memory/openhuman/bridge。"""
    llm = _MockLLM()
    gen = CandidateGenerator(llm=llm, memory=None, config=config, openhuman=None)
    # 强制关闭 bridge（避免读取本地进化产物）
    gen._bridge = None
    return gen


async def test_generate_returns_original_and_correction(generator):
    """正常情况下应返回 [原话, 人格补正] 两个候选。"""
    candidates = await generator.generate("你好", "session_test")
    assert len(candidates) == 2
    assert candidates[0].label == "原话"
    assert candidates[0].text == "你好"
    assert candidates[1].label == "人格补正"
    assert candidates[1].text == "补正后的文本"
    assert candidates[0].is_op is False


async def test_generate_empty_text_returns_only_original(generator):
    """空文本应只返回 [原话] 候选。"""
    candidates = await generator.generate("", "session_test")
    assert len(candidates) == 1
    assert candidates[0].label == "原话"

    candidates = await generator.generate("   ", "session_test")
    assert len(candidates) == 1


async def test_generate_llm_error_degrades_to_original(config):
    """LLM 抛错时应降级为只返回原话候选。"""
    llm = _MockLLM(raise_error=LLMError("network down"))
    gen = CandidateGenerator(llm=llm, memory=None, config=config, openhuman=None)
    gen._bridge = None

    candidates = await gen.generate("你好", "session_test")
    assert len(candidates) == 1
    assert candidates[0].label == "原话"


async def test_generate_empty_llm_reply_skipped(config):
    """LLM 返回空字符串时不应添加人格补正候选。"""
    llm = _MockLLM(single_reply="   ")
    gen = CandidateGenerator(llm=llm, memory=None, config=config, openhuman=None)
    gen._bridge = None

    candidates = await gen.generate("你好", "session_test")
    assert len(candidates) == 1
    assert candidates[0].label == "原话"


async def test_generate_persona_correction_stream_yields_chunks(config):
    """流式生成应按顺序 yield 各 chunk。"""
    chunks = ["你好", "喵", "~"]
    llm = _MockLLM(stream_chunks=chunks)
    gen = CandidateGenerator(llm=llm, memory=None, config=config, openhuman=None)
    gen._bridge = None

    collected = []
    async for piece in gen.generate_persona_correction_stream("hi", "s1"):
        collected.append(piece)

    assert collected == chunks


async def test_generate_persona_correction_stream_empty_text(config):
    """空文本流式生成应不 yield 任何内容。"""
    llm = _MockLLM(stream_chunks=["should_not_reach"])
    gen = CandidateGenerator(llm=llm, memory=None, config=config, openhuman=None)
    gen._bridge = None

    collected = []
    async for piece in gen.generate_persona_correction_stream("", "s1"):
        collected.append(piece)

    assert collected == []


async def test_generate_persona_correction_stream_llm_error(config):
    """LLM 流式调用抛错时应静默终止，不向上传播异常。"""
    llm = _MockLLM(stream_chunks=["x"], raise_error=LLMError("stream failed"))
    gen = CandidateGenerator(llm=llm, memory=None, config=config, openhuman=None)
    gen._bridge = None

    collected = []
    async for piece in gen.generate_persona_correction_stream("hi", "s1"):
        collected.append(piece)

    # 抛错前不应 yield 任何 chunk
    assert collected == []


def test_candidate_dataclass_defaults():
    """Candidate 数据类默认 is_op 应为 False。"""
    c = Candidate(text="x", label="原话")
    assert c.is_op is False


def test_llm_says_cannot_detects_chinese_markers():
    """_llm_says_cannot 应识别中文"无法"类标记。"""
    assert _llm_says_cannot("我无法访问网络") is True
    assert _llm_says_cannot("暂不支持此功能") is True
    assert _llm_says_cannot("我只能查询信息") is True


def test_llm_says_cannot_detects_english_markers():
    """_llm_says_cannot 应识别英文 cannot/unable 类标记（大小写不敏感）。"""
    assert _llm_says_cannot("I cannot do that") is True
    assert _llm_says_cannot("Sorry, I'm unable to help") is True
    assert _llm_says_cannot("I don't have access to that") is True


def test_llm_says_cannot_negative_cases():
    """正常回复不应被误判为"无法处理"。"""
    assert _llm_says_cannot("今天天气不错") is False
    assert _llm_says_cannot("你好的喵") is False
    assert _llm_says_cannot("") is False
    assert _llm_says_cannot(None) is False  # type: ignore[arg-type]


def test_agent_says_cannot_uses_same_logic():
    """_agent_says_cannot 应与 _llm_says_cannot 行为一致。"""
    assert _agent_says_cannot("无法执行该操作") is True
    assert _agent_says_cannot("已完成查询") is False


def test_switch_persona_updates_env(generator, monkeypatch):
    """switch_persona 应更新 PERSONA_ID 环境变量。"""
    generator.switch_persona("business")
    import os
    assert os.environ.get("PERSONA_ID") == "business"
