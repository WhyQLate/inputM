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
            # .trae/inputM/inputmethod/config.py → 向上找到 evomap 根目录的 config/
            # 优先 .trae/inputM/config（开发期），回退到 evomap/config（正式配置）
            local_config = Path(__file__).parent.parent / "config"
            root_config = Path(__file__).parent.parent.parent.parent / "config"
            config_dir = local_config if (local_config / ".env").exists() else root_config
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

    @property
    def stt_dialect(self) -> str:
        """STT 方言选择 (mandarin/cantonese/sichuan/shanghai/minnan/hakka)。

        仅 FunASR 引擎生效。mandarin 为普通话（默认），其他选项会加载
        对应方言模型，识别效果在该方言下更准确。Whisper 引擎忽略此选项。
        """
        return os.getenv("STT_DIALECT", "mandarin").lower()

    @property
    def stt_streaming_enabled(self) -> bool:
        """是否启用实时转写（流式 STT）。

        启用后，录音过程中会定时调用 recognize_partial 显示中间识别结果。
        默认 false（仅录完音后一次性识别），开启会增加 CPU 开销。
        """
        return os.getenv("STT_STREAMING_ENABLED", "false").lower() == "true"

    @property
    def stt_streaming_interval(self) -> float:
        """实时转写部分识别的间隔（秒）。

        越小越实时但 CPU 开销越大。默认 1.5 秒。
        """
        return float(os.getenv("STT_STREAMING_INTERVAL", "1.5"))

    # --- 快捷键 ---
    @property
    def voice_hotkey(self) -> str:
        return os.getenv("VOICE_HOTKEY", "ctrl+alt+v")

    # --- 隐私模式 ---
    # 进程内隐私模式开关，优先级高于环境变量 PRIVACY_MODE。
    # 候选栏 UI 可在运行时切换；启用时不写入 memory 和信号日志。
    # 注意：作为类属性存储，确保所有 InputMethodConfig 实例共享同一状态
    # （pet.py 等处会新建实例读取运行时设置）。
    _privacy_mode_runtime: bool | None = None

    @property
    def privacy_mode(self) -> bool:
        """隐私模式开关（临时对话）。

        启用后该次会话不写入 memory 和信号日志，仅用于一次性补正。
        优先级：runtime 开关 > PRIVACY_MODE 环境变量。
        """
        if InputMethodConfig._privacy_mode_runtime is not None:
            return InputMethodConfig._privacy_mode_runtime
        return os.getenv("PRIVACY_MODE", "false").lower() == "true"

    def set_privacy_mode(self, enabled: bool | None) -> None:
        """设置运行时隐私模式开关。

        Args:
            enabled: True/False 显式开关；None 清除运行时设置，回退到环境变量。
        """
        # 写入类属性，确保所有实例都能读到运行时设置
        InputMethodConfig._privacy_mode_runtime = enabled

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

    @property
    def current_persona_id(self) -> str:
        """当前人格 ID（用于资产隔离）。默认 cat。"""
        return os.getenv("PERSONA_ID", "cat")

    # 人格预设表：ID → {名称, 提示词风格描述, 桌宠资产子目录}
    PERSONAS = {
        "cat": {
            "name": "猫娘",
            "style_hint": "句尾加\"喵\"、自称\"人家\"、语气可爱活泼",
            "asset_dir": "cat",
        },
        "business": {
            "name": "商务助手",
            "style_hint": "语气专业、简洁、正式，使用敬语，适合职场沟通",
            "asset_dir": "business",
        },
    }

    # 自定义人格存储路径
    _CUSTOM_PERSONAS_PATH = Path.home() / ".inputmethod" / "personas.json"

    def _load_custom_personas(self) -> dict:
        """从 ~/.inputmethod/personas.json 加载自定义人格。

        对每个条目做字段校验，过滤掉结构不合法的项，防止文件被篡改
        后影响人格切换逻辑。
        """
        import json
        try:
            if self._CUSTOM_PERSONAS_PATH.exists():
                data = json.loads(self._CUSTOM_PERSONAS_PATH.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    return {}
                # 逐项校验：必须是 dict 且含 name/style_hint 字符串字段
                valid = {}
                for pid, info in data.items():
                    if not isinstance(pid, str) or not isinstance(info, dict):
                        continue
                    name = info.get("name")
                    style = info.get("style_hint")
                    if isinstance(name, str) and isinstance(style, str):
                        valid[pid] = {
                            "name": name,
                            "style_hint": style,
                            "asset_dir": info.get("asset_dir", "cat"),
                        }
                return valid
        except Exception as e:
            import logging
            logging.getLogger(__name__).warning("加载自定义人格失败: %s", e)
        return {}

    def _save_custom_personas(self, custom: dict) -> None:
        """保存自定义人格到 ~/.inputmethod/personas.json。

        写入前将旧文件备份为 personas.json.bak，并将文件权限限制为
        0600（仅属主可读写），避免其他用户篡改。
        """
        import json
        import os
        import logging
        log = logging.getLogger(__name__)
        try:
            self._CUSTOM_PERSONAS_PATH.parent.mkdir(parents=True, exist_ok=True)
            # 备份旧文件
            if self._CUSTOM_PERSONAS_PATH.exists():
                backup = self._CUSTOM_PERSONAS_PATH.with_suffix(".json.bak")
                try:
                    backup.write_bytes(self._CUSTOM_PERSONAS_PATH.read_bytes())
                except Exception as e:
                    log.warning("备份自定义人格失败: %s", e)
            # 写入新文件
            self._CUSTOM_PERSONAS_PATH.write_text(
                json.dumps(custom, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            # 限制权限为 0600（Windows 上 chmod 作用有限，但 POSIX 生效）
            try:
                os.chmod(self._CUSTOM_PERSONAS_PATH, 0o600)
            except Exception:
                pass
        except Exception as e:
            log.error("保存自定义人格失败: %s", e)

    def _all_personas(self) -> dict:
        """合并预设人格和自定义人格。

        自定义人格与预设 ID 冲突时记录警告（仍以自定义覆盖，便于用户
        显式替换预设），避免静默覆盖导致排查困难。
        """
        import logging
        log = logging.getLogger(__name__)
        merged = dict(self.PERSONAS)
        custom = self._load_custom_personas()
        for pid in custom:
            if pid in merged:
                log.warning(
                    "自定义人格 ID %r 与预设冲突，将覆盖预设人格", pid
                )
        merged.update(custom)
        return merged

    def add_custom_persona(self, persona_id: str, name: str, style_hint: str) -> bool:
        """添加自定义人格。

        Args:
            persona_id: 人格 ID（唯一标识，不能与预设冲突）。
            name: 人格显示名称。
            style_hint: 风格提示（用于 LLM prompt）。

        Returns:
            True 表示添加成功，False 表示 ID 已存在。
        """
        if persona_id in self.PERSONAS:
            return False
        custom = self._load_custom_personas()
        custom[persona_id] = {
            "name": name,
            "style_hint": style_hint,
            "asset_dir": "cat",  # 自定义人格回退到 cat 资产
        }
        self._save_custom_personas(custom)
        return True

    def remove_custom_persona(self, persona_id: str) -> bool:
        """删除自定义人格。

        Returns:
            True 表示删除成功，False 表示该 ID 不存在或为预设人格。
        """
        if persona_id in self.PERSONAS:
            return False
        custom = self._load_custom_personas()
        if persona_id not in custom:
            return False
        del custom[persona_id]
        self._save_custom_personas(custom)
        return True

    def get_persona_info(self, persona_id: str | None = None) -> dict:
        """获取人格信息。

        Args:
            persona_id: 人格 ID，None 则使用当前人格。

        Returns:
            人格信息字典 {name, style_hint, asset_dir}。
        """
        pid = persona_id or self.current_persona_id
        return self._all_personas().get(pid, self.PERSONAS["cat"])

    def list_personas(self) -> list[tuple[str, str]]:
        """列出所有可用人格（预设 + 自定义）。

        Returns:
            [(persona_id, persona_name), ...]
        """
        return [(pid, info["name"]) for pid, info in self._all_personas().items()]

    def list_custom_personas(self) -> list[tuple[str, str]]:
        """列出自定义人格（不含预设）。

        Returns:
            [(persona_id, persona_name), ...]
        """
        return [(pid, info["name"]) for pid, info in self._load_custom_personas().items()]

    # --- OpenHuman 智能体 ---
    @property
    def openhuman_enabled(self) -> bool:
        """是否启用 OpenHuman 智能体接入。"""
        return os.getenv("OPENHUMAN_ENABLED", "true").lower() == "true"

    @property
    def openhuman_base_url(self) -> str:
        """OpenHuman Core 服务地址。"""
        return os.getenv("OPENHUMAN_BASE_URL", "http://127.0.0.1:6186")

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
        return float(os.getenv("OPENHUMAN_TIMEOUT", "86400"))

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
    # LLM provider 预设表：每个 provider 的默认 base_url 和推荐模型
    # 用户在 .env 中设置 LLM_PROVIDER 后，如果未显式设置 LLM_BASE_URL/LLM_MODEL，
    # 会自动使用该 provider 的默认值。
    _LLM_PROVIDER_PRESETS = {
        "openai": {
            "base_url": "https://api.openai.com/v1",
            "model": "gpt-4o-mini",
            "label": "OpenAI",
        },
        "deepseek": {
            "base_url": "https://api.deepseek.com/v1",
            "model": "deepseek-chat",
            "label": "DeepSeek",
        },
        "qwen": {
            "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "model": "qwen-plus",
            "label": "通义千问",
        },
        "siliconflow": {
            "base_url": "https://api.siliconflow.cn/v1",
            "model": "deepseek-ai/DeepSeek-V4-Flash",
            "label": "SiliconFlow",
        },
        "ollama": {
            "base_url": "http://localhost:11434/v1",
            "model": "qwen2.5:7b",
            "label": "Ollama (本地)",
        },
        "anthropic": {
            # Anthropic 提供 OpenAI 兼容端点
            "base_url": "https://api.anthropic.com/v1",
            "model": "claude-3-5-haiku-latest",
            "label": "Anthropic Claude",
        },
        "moonshot": {
            "base_url": "https://api.moonshot.cn/v1",
            "model": "moonshot-v1-8k",
            "label": "Moonshot Kimi",
        },
        "custom": {
            "base_url": "",
            "model": "",
            "label": "自定义",
        },
    }

    @property
    def llm_provider(self) -> str:
        """LLM provider 选择 (openai/deepseek/qwen/siliconflow/ollama/anthropic/moonshot/custom)。

        设置后，如果未显式配置 LLM_BASE_URL/LLM_MODEL，会自动使用该 provider 的默认值。
        所有 provider 均通过 OpenAI 兼容协议调用，无需额外 SDK。
        """
        return os.getenv("LLM_PROVIDER", "custom").lower()

    @property
    def llm_api_key(self) -> str:
        return os.getenv("LLM_API_KEY", "")

    @property
    def llm_base_url(self) -> str:
        # 优先环境变量；若未设置且 provider 有预设，使用预设值
        env_url = os.getenv("LLM_BASE_URL", "")
        if env_url:
            return env_url
        preset = self._LLM_PROVIDER_PRESETS.get(self.llm_provider, {})
        return preset.get("base_url", "https://api.openai.com/v1")

    @property
    def llm_model(self) -> str:
        env_model = os.getenv("LLM_MODEL", "")
        if env_model:
            return env_model
        preset = self._LLM_PROVIDER_PRESETS.get(self.llm_provider, {})
        return preset.get("model", "gpt-4o-mini")

    @property
    def llm_timeout(self) -> float:
        return float(os.getenv("LLM_TIMEOUT", "60"))

    def list_llm_providers(self) -> list[tuple[str, str]]:
        """列出所有支持的 LLM provider。

        Returns:
            [(provider_id, label), ...]
        """
        return [(pid, p["label"]) for pid, p in self._LLM_PROVIDER_PRESETS.items()]

    def switch_llm_provider(self, provider: str) -> bool:
        """切换 LLM provider（写入环境变量，影响后续 LLMAdapter 创建）。

        Args:
            provider: provider ID（如 openai/deepseek/qwen 等）。

        Returns:
            True 表示切换成功，False 表示 provider 未知。
        """
        provider = provider.lower()
        if provider not in self._LLM_PROVIDER_PRESETS:
            return False
        os.environ["LLM_PROVIDER"] = provider
        # 清除显式 base_url 和 model，让预设生效
        # （仅在用户未明确指定时；保留以备后续重新切换）
        preset = self._LLM_PROVIDER_PRESETS[provider]
        if preset["base_url"]:
            os.environ["LLM_BASE_URL"] = preset["base_url"]
        if preset["model"]:
            os.environ["LLM_MODEL"] = preset["model"]
        return True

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
