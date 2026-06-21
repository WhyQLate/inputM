"""AI 输入法配置加载器。

从 config/.env 和 config/inputmethod.env 加载配置。
"""
from __future__ import annotations

import os
from pathlib import Path

import dotenv


class InputMethodConfig:
    """输入法统一配置管理。"""

    def __init__(self, config_dir: str | Path | None = None):
        if config_dir is None:
            config_dir = Path(__file__).parent.parent / "config"
        self.config_dir = Path(config_dir)

        # 加载主 .env（含 LLM 和记忆系统配置）
        dotenv.load_dotenv(self.config_dir / ".env", override=False)
        # 加载输入法专用配置
        dotenv.load_dotenv(self.config_dir / "inputmethod.env", override=False)

        self._resolve_paths()

    def _resolve_paths(self):
        """将相对路径解析为绝对路径。"""
        root = self.config_dir.parent
        self.memory_storage_path = _resolve_path(
            os.getenv("MEMORY_STORAGE_PATH", "./data/memory"), root
        )

    # --- STT 语音识别 ---
    @property
    def stt_engine(self) -> str:
        """STT 引擎选择 (auto/funasr/whisper)。

        auto: 自动检测，优先 funasr（中文效果更好）
        funasr: 使用 FunASR（Paraformer）引擎
        whisper: 使用 faster-whisper 引擎
        """
        return os.getenv("STT_ENGINE", "auto")

    @property
    def stt_model(self) -> str:
        return os.getenv("STT_MODEL", "paraformer-zh")

    @property
    def stt_language(self) -> str:
        return os.getenv("STT_LANGUAGE", "zh")

    @property
    def stt_device(self) -> str:
        return os.getenv("STT_DEVICE", "auto")

    @property
    def stt_compute_type(self) -> str:
        return os.getenv("STT_COMPUTE_TYPE", "int8")

    # --- 快捷键 ---
    @property
    def voice_hotkey(self) -> str:
        return os.getenv("VOICE_HOTKEY", "ctrl+space")

    @property
    def quick_hotkey(self) -> str:
        return os.getenv("QUICK_HOTKEY", "ctrl+shift+space")

    # --- 候选生成 ---
    @property
    def candidate_count(self) -> int:
        return int(os.getenv("CANDIDATE_COUNT", "4"))

    @property
    def enable_translation(self) -> bool:
        return os.getenv("ENABLE_TRANSLATION", "false").lower() == "true"

    @property
    def target_language(self) -> str:
        return os.getenv("TARGET_LANGUAGE", "en")

    # --- Agent 人格 ---
    @property
    def persona(self) -> str:
        """Agent 人格名称，用于人格补正。默认为"猫娘"。"""
        return os.getenv("PERSONA", "猫娘")

    # --- OpenHuman 智能体 ---
    @property
    def openhuman_enabled(self) -> bool:
        """是否启用 OpenHuman 智能体接入。"""
        return os.getenv("OPENHUMAN_ENABLED", "true").lower() == "true"

    @property
    def openhuman_base_url(self) -> str:
        """OpenHuman Core 服务地址。"""
        return os.getenv("OPENHUMAN_BASE_URL", "http://127.0.0.1:7788")

    @property
    def openhuman_auth_token(self) -> str:
        """OpenHuman RPC 鉴权 Token。

        优先读取环境变量 OPENHUMAN_AUTH_TOKEN；
        若未设置，则尝试从默认 token 文件读取
        (~/.openhuman/core.token，由 `openhuman run` 启动时自动生成)。
        """
        token = os.getenv("OPENHUMAN_AUTH_TOKEN", "").strip()
        if token:
            return token
        # 自动从默认 token 文件读取
        token_file = Path.home() / ".openhuman" / "core.token"
        if token_file.exists():
            try:
                return token_file.read_text(encoding="utf-8").strip()
            except Exception:
                pass
        return ""

    @property
    def openhuman_agent_id(self) -> str:
        """OpenHuman Agent profile ID（可选）。"""
        return os.getenv("OPENHUMAN_AGENT_ID", "")

    @property
    def openhuman_timeout(self) -> float:
        """OpenHuman Agent 回复超时（秒）。"""
        return float(os.getenv("OPENHUMAN_TIMEOUT", "60"))

    # --- Evolver 自进化 ---
    @property
    def evolver_enabled(self) -> bool:
        """是否启用 Evolver 自进化。"""
        return os.getenv("EVOLVER_ENABLED", "true").lower() == "true"

    @property
    def evolver_path(self) -> str:
        """Evolver 项目路径（含 index.js 的目录）。"""
        return os.getenv("EVOLVER_PATH", "")

    @property
    def evolver_strategy(self) -> str:
        """进化策略：balanced / aggressive / conservative。"""
        return os.getenv("EVOLVE_STRATEGY", "balanced")

    @property
    def evolver_poll_interval(self) -> int:
        """进化产物轮询间隔（秒）。"""
        return int(os.getenv("EVOLVER_POLL_INTERVAL", "300"))

    @property
    def a2a_hub_url(self) -> str:
        """EvoMap A2A Hub URL。"""
        return os.getenv("A2A_HUB_URL", "https://evomap.ai")

    # --- 桌宠 ---
    @property
    def pet_size(self) -> int:
        return int(os.getenv("PET_SIZE", "64"))

    # --- 静默检测 ---
    @property
    def silence_duration(self) -> float:
        return float(os.getenv("SILENCE_DURATION", "2.0"))

    # --- LLM 配置 ---
    @property
    def llm_api_key(self) -> str:
        return os.getenv("LLM_API_KEY", "")

    @property
    def llm_base_url(self) -> str:
        return os.getenv("LLM_BASE_URL", "https://api.openai.com/v1")

    @property
    def llm_model(self) -> str:
        return os.getenv("LLM_MODEL", "gpt-4o-mini")

    @property
    def llm_timeout(self) -> float:
        return float(os.getenv("LLM_TIMEOUT", "60"))

    # --- 上下文 ---
    @property
    def context_token_budget(self) -> int:
        return int(os.getenv("CONTEXT_TOKEN_BUDGET", "32000"))

    @property
    def auto_archive_threshold(self) -> int:
        return int(os.getenv("AUTO_ARCHIVE_THRESHOLD", "50"))


def _resolve_path(path_str: str, root: Path) -> str:
    p = Path(path_str)
    if p.is_absolute():
        return str(p)
    return str((root / p).resolve())
