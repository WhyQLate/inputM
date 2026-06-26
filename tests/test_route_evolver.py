"""RouteEvolver 路由进化器测试。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from evomap.pipeline.route_evolver import RouteEvolver, _DEFAULT_OPENHUMAN_KEYWORDS


@pytest.fixture
def evolver(tmp_path):
    """使用临时 memory 目录的 RouteEvolver。"""
    return RouteEvolver(memory_dir=tmp_path / "memory")


def _write_log(path: Path, entries: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        for e in entries:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")


def test_evolve_empty_log_returns_default(evolver):
    """无路由日志时 evolve 应返回默认配置。"""
    config = evolver.evolve()
    assert "openhuman_keywords" in config
    assert "llm_keywords" in config
    assert config["openhuman_keywords"]  # 非空（含默认关键词）
    # 默认配置应包含原始默认关键词
    for kw in _DEFAULT_OPENHUMAN_KEYWORDS:
        assert kw in config["openhuman_keywords"]


def test_get_openhuman_keywords_default(evolver):
    """无 route_keywords.json 时应返回默认关键词列表。"""
    keywords = evolver.get_openhuman_keywords()
    assert "http://" in keywords
    assert "执行" in keywords


def test_get_llm_keywords_default_empty(evolver):
    """无配置时 LLM 关键词应为空列表。"""
    assert evolver.get_llm_keywords() == []


def test_evolve_detects_misroutes(evolver, tmp_path):
    r"""evolve 应识别误判（openhuman + fallback_reason）并提取高频词。

    _extract_bad_keywords 用正则 [\w\u4e00-\u9fff]+ 分词，连续中文算一个 token。
    因此用空格分隔的"测试"才能作为独立 token 被提取。
    """
    log_path = tmp_path / "memory" / "route_log.jsonl"
    entries = [
        # 成功路由
        {"route": "openhuman", "fallback_reason": "", "message_preview": "读取文件"},
        # 误判：同一个独立 token "测试" 出现 2 次 → 应被识别为 bad_keyword
        {"route": "openhuman", "fallback_reason": "timeout", "message_preview": "执行 测试"},
        {"route": "openhuman", "fallback_reason": "error", "message_preview": "查询 测试"},
        # LLM 路由（不参与误判分析）
        {"route": "llm", "fallback_reason": "", "message_preview": "你好"},
    ]
    _write_log(log_path, entries)

    config = evolver.evolve()

    assert config["stats"]["total_routes"] == 4
    assert config["stats"]["misroutes"] == 2
    assert config["stats"]["success_routes"] == 1
    # "测试" 作为独立 token 出现 2 次（>=2）→ 应被标记为 bad_keyword
    assert "测试" in config["bad_keywords"]
    # bad_keywords 应被加入 llm_keywords
    assert "测试" in config["llm_keywords"]


def test_evolve_persists_config(evolver, tmp_path):
    """evolve 后应把配置写入 route_keywords.json。"""
    log_path = tmp_path / "memory" / "route_log.jsonl"
    _write_log(log_path, [
        {"route": "llm", "fallback_reason": "", "message_preview": "hello"},
    ])

    evolver.evolve()

    config_file = tmp_path / "memory" / "route_keywords.json"
    assert config_file.exists()
    saved = json.loads(config_file.read_text(encoding="utf-8"))
    assert "openhuman_keywords" in saved
    assert "stats" in saved


def test_evolve_idempotent_when_no_misroutes(evolver, tmp_path):
    """无误判时 evolve 不应移除任何关键词。"""
    log_path = tmp_path / "memory" / "route_log.jsonl"
    _write_log(log_path, [
        {"route": "openhuman", "fallback_reason": "", "message_preview": "执行命令"},
        {"route": "llm", "fallback_reason": "", "message_preview": "你好"},
    ])

    config = evolver.evolve()
    assert config["stats"]["misroutes"] == 0
    assert config["bad_keywords"] == []
    assert config["stats"]["keywords_removed"] == 0


def test_evolve_reads_existing_config(evolver, tmp_path):
    """已存在的 route_keywords.json 应被加载，而非重置为默认。

    注意：空日志时 evolve() 直接返回 _load_config()，不合并默认关键词。
    默认关键词合并发生在有日志的进化流程中（见 test_evolve_empty_log_returns_default）。
    """
    config_path = tmp_path / "memory" / "route_keywords.json"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(
        json.dumps({
            "openhuman_keywords": ["custom_kw"],
            "llm_keywords": ["excluded_kw"],
            "bad_keywords": ["excluded_kw"],
        }, ensure_ascii=False),
        encoding="utf-8",
    )

    # 无日志 → evolve 直接返回加载的配置（不合并默认关键词）
    config = evolver.evolve()
    assert "custom_kw" in config["openhuman_keywords"]
    assert "excluded_kw" in config["llm_keywords"]
    assert "excluded_kw" in config["bad_keywords"]
