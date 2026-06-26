"""pytest 共享夹具。

- 把项目根目录加入 sys.path，使 `inputmethod` 与 `evomap` 包可被导入。
- 提供 `env_clean` 夹具：测试期间备份并清空影响配置的关键环境变量，结束后恢复。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

# 项目根目录（pyproject.toml 所在目录）加入 sys.path
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

# 测试期间需要隔离的环境变量前缀/名称
_ENV_KEYS = [
    "STT_ENGINE", "STT_MODEL", "STT_LANGUAGE", "STT_DEVICE",
    "STT_COMPUTE_TYPE", "STT_DIALECT", "STT_STREAMING_ENABLED",
    "STT_STREAMING_INTERVAL", "VOICE_HOTKEY", "QUICK_HOTKEY",
    "PRIVACY_MODE", "PERSONA", "PERSONA_ID", "LLM_PROVIDER",
    "LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL", "LLM_TIMEOUT",
    "CANDIDATE_COUNT", "ENABLE_TRANSLATION", "TARGET_LANGUAGE",
    "OPENHUMAN_ENABLED", "OPENHUMAN_BASE_URL", "OPENHUMAN_AUTH_TOKEN",
    "OPENHUMAN_AGENT_ID", "OPENHUMAN_TIMEOUT",
    "MEMORY_STORAGE_PATH", "SILENCE_DURATION", "PET_SIZE",
    "CONTEXT_TOKEN_BUDGET", "AUTO_ARCHIVE_THRESHOLD",
]


@pytest.fixture
def env_clean(monkeypatch):
    """清空影响 InputMethodConfig 的环境变量，避免本机 .env 污染测试。"""
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    yield


@pytest.fixture
def tmp_config_dir(tmp_path, monkeypatch):
    """提供一个临时 config 目录，写入空 .env，避免加载本机 config/.env。"""
    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / ".env").write_text("", encoding="utf-8")
    # 切换工作目录到 tmp_path，让 data/memory 等相对路径落到临时目录
    monkeypatch.chdir(tmp_path)
    return cfg
