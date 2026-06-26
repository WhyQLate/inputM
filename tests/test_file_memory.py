"""FileMemory 文件记忆系统 CRUD 测试。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from evomap.adapters.file_memory import FileMemory


@pytest.fixture
async def memory(tmp_path):
    """初始化一个使用临时目录的 FileMemory。"""
    mem = FileMemory(storage_path=tmp_path / "memory")
    await mem.initialize()
    assert mem._initialized is True
    yield mem
    await mem.close()


async def test_initialize_creates_dirs(tmp_path):
    """initialize 应创建 sessions 和 archives 子目录。"""
    storage = tmp_path / "mem"
    mem = FileMemory(storage_path=storage)
    await mem.initialize()
    assert (storage / "sessions").is_dir()
    assert (storage / "archives").is_dir()


async def test_save_and_get_context(memory):
    """save_conversation 后 get_context 应返回近期对话。"""
    await memory.save_conversation("s1", "你好", "你好呀")
    ctx = await memory.get_context("s1")
    assert "你好" in ctx
    assert "你好呀" in ctx
    assert "用户" in ctx
    assert "助手" in ctx


async def test_get_context_empty_for_unknown_session(memory):
    """未知会话的上下文应为空字符串。"""
    ctx = await memory.get_context("never_existed")
    assert ctx == ""


async def test_get_context_respects_token_budget(memory):
    """token_budget 较小时应截断，只保留最近消息。"""
    # 写入 5 轮对话（10 条消息），每条消息 30 字符 ≈ 60 tokens
    for i in range(5):
        await memory.save_conversation(
            "s2", f"用户消息编号{i}" * 5, f"助手回复编号{i}" * 5,
        )

    # budget=70 仅能装入 1 条消息（60 tokens），不应为空
    ctx = await memory.get_context("s2", token_budget=70)
    assert ctx  # 非空
    # 应只包含最后一条消息（助手回复编号4）
    assert "编号4" in ctx
    assert "编号0" not in ctx  # 最早的消息不应出现

    # 大预算应返回全部
    ctx_full = await memory.get_context("s2", token_budget=100000)
    assert "编号0" in ctx_full
    assert "编号4" in ctx_full


async def test_search_memory(memory):
    """search_memory 应返回包含关键词的消息。"""
    await memory.save_conversation("s3", "今天天气真好", "是的很适合散步")
    await memory.save_conversation("s3", "明天会下雨吗", "预报说会下雨")

    results = await memory.search_memory("s3", "天气", limit=3)
    assert any("天气" in r for r in results)

    # 不存在的关键词
    empty = await memory.search_memory("s3", "完全不存在的词", limit=3)
    assert empty == []

    # 空查询
    assert await memory.search_memory("s3", "", limit=3) == []


async def test_search_memory_unknown_session(memory):
    assert await memory.search_memory("unknown", "anything", limit=3) == []


async def test_archive_session(memory):
    """archive_session 应把旧消息移到归档，会话只保留最近 N 条。"""
    # 写入 6 轮对话 = 12 条消息
    for i in range(6):
        await memory.save_conversation("s4", f"u{i}", f"a{i}")

    # 保留最近 4 条，归档 8 条
    await memory.archive_session("s4", keep_recent_count=4)

    # 会话文件应只剩 4 条
    session_file: Path = memory._session_file("s4")
    messages = json.loads(session_file.read_text(encoding="utf-8"))
    assert len(messages) == 4
    # 保留的是最后 4 条（u5, a5, u4, a4 顺序倒过来取最后4 → 最后4条）
    contents = [m["content"] for m in messages]
    assert "u5" in contents[-2]  # 最后一条 assistant 是 a5，倒数第二条是 u5
    assert "a5" in contents[-1]

    # 归档文件应存在
    archives = list(memory._archives_dir.glob("s4_*.json"))
    assert len(archives) == 1
    archived = json.loads(archives[0].read_text(encoding="utf-8"))
    assert len(archived) == 8


async def test_archive_session_noop_when_small(memory):
    """消息数 <= keep_recent_count 时不应归档。"""
    await memory.save_conversation("s5", "u0", "a0")
    await memory.archive_session("s5", keep_recent_count=10)
    # 不应产生归档文件
    assert not list(memory._archives_dir.glob("s5_*.json"))


async def test_get_long_term_context(memory):
    """get_long_term_context 应在归档中搜索相关内容。"""
    for i in range(6):
        await memory.save_conversation("s6", f"关于天气的讨论{i}", f"回答{i}")
    await memory.archive_session("s6", keep_recent_count=4)

    long_term = await memory.get_long_term_context("s6", "天气")
    assert "天气" in long_term


async def test_get_long_term_context_no_archive(memory):
    """无归档时应返回空字符串。"""
    await memory.save_conversation("s7", "hello", "hi")
    result = await memory.get_long_term_context("s7", "hello")
    assert result == ""


async def test_persistence_across_instances(tmp_path):
    """同一 storage_path 的两个 FileMemory 实例应能读到对方写入的数据。"""
    storage = tmp_path / "persist"
    mem1 = FileMemory(storage_path=storage)
    await mem1.initialize()
    await mem1.save_conversation("shared", "ping", "pong")
    await mem1.close()

    mem2 = FileMemory(storage_path=storage)
    await mem2.initialize()
    ctx = await mem2.get_context("shared")
    assert "ping" in ctx
    assert "pong" in ctx
    await mem2.close()
