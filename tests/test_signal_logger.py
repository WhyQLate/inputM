"""signal_logger 信号记录测试。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from evomap.pipeline import signal_logger


@pytest.fixture
def isolated_signals(tmp_path, monkeypatch):
    """把信号文件指向临时目录，并重置隐私模式。"""
    signals_file = tmp_path / "data" / "memory" / "user_signals.jsonl"
    signals_file.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(signal_logger, "_SIGNALS_FILE", signals_file)
    signal_logger.set_privacy_mode(False)
    yield signals_file
    signal_logger.set_privacy_mode(False)


def test_privacy_mode_toggle():
    """set_privacy_mode / is_privacy_mode 应正确反映状态。"""
    signal_logger.set_privacy_mode(True)
    assert signal_logger.is_privacy_mode() is True

    signal_logger.set_privacy_mode(False)
    assert signal_logger.is_privacy_mode() is False


def test_log_signal_writes_file(isolated_signals):
    """log_signal 应向 jsonl 文件追加一条记录。"""
    signal_logger.log_signal("test_type", key1="value1", key2=42)

    assert isolated_signals.exists()
    lines = isolated_signals.read_text(encoding="utf-8").strip().split("\n")
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["type"] == "test_type"
    assert entry["key1"] == "value1"
    assert entry["key2"] == 42
    assert "timestamp" in entry


def test_log_signal_skipped_in_privacy_mode(isolated_signals):
    """隐私模式启用时不应写入文件。"""
    signal_logger.set_privacy_mode(True)
    try:
        signal_logger.log_signal("should_not_log", data="x")
        # 文件可能尚未创建
        if isolated_signals.exists():
            assert isolated_signals.read_text(encoding="utf-8") == ""
    finally:
        signal_logger.set_privacy_mode(False)


def test_log_candidate_selected(isolated_signals):
    """log_candidate_selected 应写入带 is_persona_accepted 字段的记录。"""
    signal_logger.log_candidate_selected(
        label="人格补正",
        original="你好",
        selected="你好喵",
        session_id="s1",
    )
    entry = json.loads(isolated_signals.read_text(encoding="utf-8").strip())
    assert entry["type"] == "candidate_selected"
    assert entry["label"] == "人格补正"
    assert entry["original"] == "你好"
    assert entry["selected"] == "你好喵"
    assert entry["is_persona_accepted"] is True
    assert entry["session_id"] == "s1"


def test_log_candidate_cancelled(isolated_signals):
    signal_logger.log_candidate_cancelled(session_id="s2")
    entry = json.loads(isolated_signals.read_text(encoding="utf-8").strip())
    assert entry["type"] == "candidate_cancelled"
    assert entry["session_id"] == "s2"


def test_log_feedback_submitted(isolated_signals):
    signal_logger.log_feedback_submitted(
        feedback="别加那么多喵",
        original="你好",
        correction="你好喵喵",
        session_id="s3",
    )
    entry = json.loads(isolated_signals.read_text(encoding="utf-8").strip())
    assert entry["type"] == "feedback_submitted"
    assert entry["feedback"] == "别加那么多喵"
    assert entry["session_id"] == "s3"


def test_log_route_decision(isolated_signals):
    signal_logger.log_route_decision(
        message="帮我查天气",
        route="openhuman",
        elapsed=15.3,
        fallback_reason="",
        session_id="s4",
    )
    entry = json.loads(isolated_signals.read_text(encoding="utf-8").strip())
    assert entry["type"] == "route_decision"
    assert entry["route"] == "openhuman"
    assert entry["elapsed"] == 15.3
    # 15.3 > 10.0 → is_fast 应为 False
    assert entry["is_fast"] is False


def test_log_openhuman_reply(isolated_signals):
    signal_logger.log_openhuman_reply(
        message="查天气",
        reply="今天晴",
        elapsed=5.0,
        success=True,
        session_id="s5",
    )
    entry = json.loads(isolated_signals.read_text(encoding="utf-8").strip())
    assert entry["type"] == "openhuman_reply"
    assert entry["success"] is True
    assert entry["is_fast"] is True  # 5.0 < 10.0


def test_get_signal_stats_empty(tmp_path, monkeypatch):
    """无信号文件时应返回 {total: 0}。"""
    monkeypatch.setattr(
        signal_logger,
        "_SIGNALS_FILE",
        tmp_path / "nonexistent" / "user_signals.jsonl",
    )
    stats = signal_logger.get_signal_stats()
    assert stats == {"total": 0}


def test_get_signal_stats(isolated_signals):
    """统计应正确聚合多种信号类型。"""
    signal_logger.log_candidate_selected(
        label="人格补正", original="a", selected="b", session_id="s",
    )
    signal_logger.log_candidate_selected(
        label="原话", original="a", selected="a", session_id="s",
    )
    signal_logger.log_route_decision(
        message="m", route="llm", elapsed=2.0, fallback_reason="", session_id="s",
    )
    signal_logger.log_openhuman_reply(
        message="m", reply="r", elapsed=8.0, success=True, session_id="s",
    )
    signal_logger.log_openhuman_reply(
        message="m", reply="", elapsed=20.0, success=False, error_type="timeout",
        session_id="s",
    )

    stats = signal_logger.get_signal_stats()
    assert stats["total"] == 5
    assert stats["candidate_selected"] == 2
    assert stats["persona_accepted"] == 1  # 仅 label=人格补正 那条
    assert stats["route_decision"] == 1
    assert stats["openhuman_reply"] == 2
    assert stats["openhuman_success"] == 1
    assert stats["openhuman_fast"] == 1  # 只有 8.0s 那条
    # 平均 elapsed = (8.0 + 20.0) / 2 = 14.0
    assert stats["avg_openhuman_elapsed"] == 14.0
