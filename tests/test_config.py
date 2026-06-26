"""InputMethodConfig 配置加载测试。"""
from __future__ import annotations

import os

import pytest

from inputmethod.config import InputMethodConfig


def test_defaults(env_clean, tmp_config_dir):
    """无任何环境变量时应返回文档约定的默认值。"""
    cfg = InputMethodConfig(config_dir=tmp_config_dir)
    assert cfg.stt_engine == "auto"
    assert cfg.stt_model == "paraformer-zh"
    assert cfg.stt_language == "zh"
    assert cfg.stt_dialect == "mandarin"
    assert cfg.stt_streaming_enabled is False
    assert cfg.stt_streaming_interval == 1.5
    assert cfg.voice_hotkey == "ctrl+alt+v"
    assert cfg.privacy_mode is False
    assert cfg.persona == "猫娘"
    assert cfg.current_persona_id == "cat"
    assert cfg.candidate_count == 4
    assert cfg.silence_duration == 2.0


def test_env_overrides(env_clean, tmp_config_dir, monkeypatch):
    """环境变量应覆盖默认值。"""
    monkeypatch.setenv("STT_ENGINE", "whisper")
    monkeypatch.setenv("STT_DIALECT", "cantonese")
    monkeypatch.setenv("STT_STREAMING_ENABLED", "true")
    monkeypatch.setenv("STT_STREAMING_INTERVAL", "0.8")
    monkeypatch.setenv("PRIVACY_MODE", "true")
    monkeypatch.setenv("VOICE_HOTKEY", "alt+space")
    monkeypatch.setenv("PERSONA", "商务助手")
    monkeypatch.setenv("PERSONA_ID", "business")

    cfg = InputMethodConfig(config_dir=tmp_config_dir)
    assert cfg.stt_engine == "whisper"
    assert cfg.stt_dialect == "cantonese"
    assert cfg.stt_streaming_enabled is True
    assert cfg.stt_streaming_interval == 0.8
    assert cfg.privacy_mode is True
    assert cfg.voice_hotkey == "alt+space"
    assert cfg.persona == "商务助手"
    assert cfg.current_persona_id == "business"


def test_privacy_mode_runtime_overrides_env(env_clean, tmp_config_dir, monkeypatch):
    """运行时开关优先级高于 PRIVACY_MODE 环境变量。"""
    monkeypatch.setenv("PRIVACY_MODE", "true")
    cfg = InputMethodConfig(config_dir=tmp_config_dir)
    assert cfg.privacy_mode is True

    cfg.set_privacy_mode(False)
    assert cfg.privacy_mode is False

    cfg.set_privacy_mode(None)
    assert cfg.privacy_mode is True  # 回退到环境变量


def test_llm_provider_presets(env_clean, tmp_config_dir):
    """未显式配置 LLM_BASE_URL/LLM_MODEL 时，应回退到 provider 预设。"""
    cfg = InputMethodConfig(config_dir=tmp_config_dir)

    # 默认 custom → 预设的 base_url/model 为空字符串（用户需自行配置）
    assert cfg.llm_provider == "custom"
    assert cfg.llm_base_url == ""
    assert cfg.llm_model == ""

    providers = dict(cfg.list_llm_providers())
    assert "openai" in providers
    assert "deepseek" in providers
    assert "qwen" in providers
    assert "siliconflow" in providers
    assert "ollama" in providers
    assert "anthropic" in providers
    assert "moonshot" in providers
    assert "custom" in providers


def test_switch_llm_provider(env_clean, tmp_config_dir):
    """switch_llm_provider 应写入环境变量，使后续属性读取返回预设值。"""
    cfg = InputMethodConfig(config_dir=tmp_config_dir)
    assert cfg.switch_llm_provider("deepseek") is True
    assert cfg.llm_provider == "deepseek"
    assert cfg.llm_base_url == "https://api.deepseek.com/v1"
    assert cfg.llm_model == "deepseek-chat"

    # 未知 provider 应返回 False
    assert cfg.switch_llm_provider("nonexistent_provider") is False


def test_explicit_llm_env_overrides_preset(env_clean, tmp_config_dir, monkeypatch):
    """显式设置 LLM_BASE_URL/LLM_MODEL 时应优先于 provider 预设。"""
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("LLM_BASE_URL", "https://my.proxy/v1")
    monkeypatch.setenv("LLM_MODEL", "my-custom-model")
    cfg = InputMethodConfig(config_dir=tmp_config_dir)
    assert cfg.llm_base_url == "https://my.proxy/v1"
    assert cfg.llm_model == "my-custom-model"


def test_get_persona_info(env_clean, tmp_config_dir):
    """get_persona_info 应返回预设人格信息，未知 ID 回退到 cat。"""
    cfg = InputMethodConfig(config_dir=tmp_config_dir)
    cat = cfg.get_persona_info("cat")
    assert cat["name"] == "猫娘"
    assert "style_hint" in cat

    business = cfg.get_persona_info("business")
    assert business["name"] == "商务助手"

    # 未知 ID 回退到 cat
    unknown = cfg.get_persona_info("does_not_exist")
    assert unknown["name"] == "猫娘"


def test_list_personas(env_clean, tmp_config_dir):
    """list_personas 应至少包含预设人格。"""
    cfg = InputMethodConfig(config_dir=tmp_config_dir)
    personas = dict(cfg.list_personas())
    assert "cat" in personas
    assert "business" in personas
    assert personas["cat"] == "猫娘"


def test_custom_persona_crud(env_clean, tmp_config_dir, monkeypatch, tmp_path):
    """自定义人格的添加/列出/删除流程。"""
    # 把自定义人格文件指向临时目录，避免污染用户家目录
    custom_path = tmp_path / "personas.json"
    monkeypatch.setattr(InputMethodConfig, "_CUSTOM_PERSONAS_PATH", custom_path)

    cfg = InputMethodConfig(config_dir=tmp_config_dir)

    # 添加
    assert cfg.add_custom_persona("test_pid", "测试人格", "测试风格") is True
    # 与预设冲突应失败
    assert cfg.add_custom_persona("cat", "重复", "x") is False

    # 列出
    custom = dict(cfg.list_custom_personas())
    assert "test_pid" in custom
    assert custom["test_pid"] == "测试人格"

    all_personas = dict(cfg.list_personas())
    assert "test_pid" in all_personas

    # 删除
    assert cfg.remove_custom_persona("test_pid") is True
    assert cfg.remove_custom_persona("test_pid") is False  # 已删除
    # 预设人格不可删除
    assert cfg.remove_custom_persona("cat") is False


def test_memory_storage_path_resolution(env_clean, tmp_config_dir, monkeypatch):
    """MEMORY_STORAGE_PATH 相对路径应解析为相对 config 父目录的绝对路径。"""
    monkeypatch.setenv("MEMORY_STORAGE_PATH", "./data/memory")
    cfg = InputMethodConfig(config_dir=tmp_config_dir)
    assert os.path.isabs(cfg.memory_storage_path)
    assert cfg.memory_storage_path.endswith("data" + os.sep + "memory")
