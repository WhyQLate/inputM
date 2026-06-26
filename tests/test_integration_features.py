"""P0/P1/P2 功能集成验证测试。

对每个已实现的功能做端到端验证，确保模块可导入、接口存在、核心逻辑可用。
不依赖真实网络服务和可选重型依赖（funasr/PyQt6 用 importorskip 隔离）。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


# ═══════════════════════════════════════════════════════════════
# P0-3: SSRF 防护（_is_safe_url）— 已在 test_ssrf_protection.py 覆盖
# P0-4: config 默认值统一 — 已在 test_config.py 覆盖
# 此处验证 P0-1/P0-2/P0-5/P0-6
# ═══════════════════════════════════════════════════════════════


# ── P0-1: API Key 清理 + .env.example 存在 ──

def test_p0_1_env_example_exists():
    """config/.env.example 应存在且不含真实密钥。"""
    from inputmethod.config import InputMethodConfig
    # 找到项目根的 config 目录
    project_root = Path(__file__).resolve().parent.parent
    env_example = project_root / "config" / ".env.example"
    assert env_example.exists(), "config/.env.example 应存在"
    content = env_example.read_text(encoding="utf-8")
    # 应包含 LLM_API_KEY 占位符
    assert "LLM_API_KEY" in content
    # 不应包含真实密钥（sk- 开头的长字符串）
    assert "sk-xxxxxxxx" in content or "your-api-key" in content.lower() or "sk-xxx" in content


def test_p0_1_gitignore_contains_env():
    """inputM/.gitignore 应包含 .env 排除规则。"""
    project_root = Path(__file__).resolve().parent.parent
    gitignore = project_root / ".gitignore"
    assert gitignore.exists()
    content = gitignore.read_text(encoding="utf-8")
    assert ".env" in content


# ── P0-5: web_search 已下线 ──

def test_p0_5_web_search_removed_from_tools():
    """tools.py 中不应存在 web_search 工具定义或执行分支。"""
    from inputmethod.agent import tools

    # TOOL_DEFINITIONS 只应包含 get_current_date
    tool_names = [t["function"]["name"] for t in tools.TOOL_DEFINITIONS]
    assert "web_search" not in tool_names
    assert "get_current_date" in tool_names

    # execute_tool 不应认识 web_search
    result = tools.execute_tool("web_search", {"query": "test"})
    assert "未知工具" in result or "not found" in result.lower()


def test_p0_5_get_current_date_tool_works():
    """get_current_date 工具应正常返回日期文本。"""
    from inputmethod.agent.tools import execute_tool
    result = execute_tool("get_current_date", {})
    assert "当前日期" in result
    assert "星期" in result


# ── P0-6: 硬编码路径移除 + OPENHUMAN_BINARY 环境变量 ──

def test_p0_6_no_hardcoded_openhuman_path():
    """candidates.py 不应包含硬编码的 openhuman.exe 路径。"""
    project_root = Path(__file__).resolve().parent.parent
    candidates_file = project_root / "inputmethod" / "agent" / "candidates.py"
    content = candidates_file.read_text(encoding="utf-8")
    # 不应包含硬编码的 target/release 路径
    assert "target" not in content.lower() or "target/release" not in content
    # 不应包含绝对硬编码路径 f:\untitled
    assert "f:\\untitled" not in content.lower()
    assert "f:/untitled" not in content.lower()


def test_p0_6_openhuman_binary_env_var_used():
    """candidates.py 应通过 OPENHUMAN_BINARY 环境变量查找二进制。"""
    project_root = Path(__file__).resolve().parent.parent
    candidates_file = project_root / "inputmethod" / "agent" / "candidates.py"
    content = candidates_file.read_text(encoding="utf-8")
    assert "OPENHUMAN_BINARY" in content
    assert 'os.environ.get("OPENHUMAN_BINARY")' in content or \
           'os.environ.get("OPENHUMAN_BINARY", "")' in content


# ═══════════════════════════════════════════════════════════════
# P1-7: 实时转写（流式 STT）
# ═══════════════════════════════════════════════════════════════

def test_p1_7_stt_engine_base_streaming_interface():
    """STTEngine 基类应提供流式识别接口。"""
    from inputmethod.stt.engine import STTEngine

    # 基类应有这三个方法
    assert hasattr(STTEngine, "supports_streaming")
    assert hasattr(STTEngine, "recognize_partial")
    assert hasattr(STTEngine, "get_recording_snapshot")


def test_p1_7_funasr_supports_streaming():
    """FunASRSTTEngine 应声明支持流式识别。"""
    from inputmethod.stt.engine import FunASRSTTEngine
    # 检查类定义中 supports_streaming 返回 True（不实例化，避免依赖 funasr）
    import inspect
    src = inspect.getsource(FunASRSTTEngine.supports_streaming)
    assert "True" in src


def test_p1_7_whisper_not_support_streaming_by_default():
    """WhisperSTTEngine 不覆盖 supports_streaming → 基类默认 False。"""
    from inputmethod.stt.engine import WhisperSTTEngine
    import inspect
    # WhisperSTTEngine 不应覆盖 supports_streaming
    if "supports_streaming" in WhisperSTTEngine.__dict__:
        pytest.fail("WhisperSTTEngine 不应覆盖 supports_streaming")
    # 继承基类默认值 False
    assert "supports_streaming" in dir(WhisperSTTEngine)


def test_p1_7_capture_has_buffer_snapshot():
    """AudioCapture 应提供 get_buffer_snapshot 方法用于实时转写。"""
    from inputmethod.stt.capture import AudioCapture
    assert hasattr(AudioCapture, "get_buffer_snapshot")


def test_p1_7_config_streaming_options(env_clean, tmp_config_dir):
    """InputMethodConfig 应提供流式转写配置项。"""
    from inputmethod.config import InputMethodConfig
    cfg = InputMethodConfig(config_dir=tmp_config_dir)
    assert hasattr(cfg, "stt_streaming_enabled")
    assert hasattr(cfg, "stt_streaming_interval")
    assert cfg.stt_streaming_enabled is False  # 默认关闭
    assert cfg.stt_streaming_interval == 1.5


# ═══════════════════════════════════════════════════════════════
# P1-8: 方言支持 — 已在 test_engine_helpers.py 覆盖方言映射
# ═══════════════════════════════════════════════════════════════

def test_p1_8_config_dialect_option(env_clean, tmp_config_dir, monkeypatch):
    """InputMethodConfig 应支持 STT_DIALECT 配置。"""
    from inputmethod.config import InputMethodConfig
    monkeypatch.setenv("STT_DIALECT", "cantonese")
    cfg = InputMethodConfig(config_dir=tmp_config_dir)
    assert cfg.stt_dialect == "cantonese"


# ═══════════════════════════════════════════════════════════════
# P1-9: 场景感知
# ═══════════════════════════════════════════════════════════════

def test_p1_9_context_sensing_importable():
    """context_sensing 模块应可导入。"""
    from inputmethod.agent import context_sensing
    assert hasattr(context_sensing, "get_scene_context")
    assert hasattr(context_sensing, "build_scene_hint_for_llm")
    assert hasattr(context_sensing, "redact_window_title")
    assert hasattr(context_sensing, "SceneContext")


def test_p1_9_scene_context_dataclass():
    """SceneContext 数据类应有正确字段。"""
    from inputmethod.agent.context_sensing import SceneContext
    ctx = SceneContext()
    assert ctx.app_name == ""
    assert ctx.window_title == ""
    assert ctx.category == "unknown"
    assert ctx.hint == ""
    assert ctx.is_empty() is True

    ctx2 = SceneContext(app_name="Code.exe", category="ide")
    assert ctx2.is_empty() is False


def test_p1_9_categorize_rules():
    """_categorize 应正确识别 7 类应用场景。"""
    from inputmethod.agent.context_sensing import _categorize

    # IDE
    cat, hint = _categorize("Code.exe")
    assert cat == "ide"
    assert "VS Code" in hint

    # 聊天
    cat, _ = _categorize("WeChat.exe")
    assert cat == "chat"

    # 浏览器
    cat, _ = _categorize("chrome.exe")
    assert cat == "browser"

    # 办公
    cat, _ = _categorize("WINWORD.exe")  # 大小写不敏感
    assert cat == "office"

    # 终端
    cat, _ = _categorize("powershell.exe")
    assert cat == "terminal"

    # 邮件
    cat, _ = _categorize("outlook.exe")
    assert cat == "email"

    # 笔记
    cat, _ = _categorize("obsidian.exe")
    assert cat == "notes"

    # 未知
    cat, hint = _categorize("unknownapp.exe")
    assert cat == "unknown"
    assert hint == ""


def test_p1_9_build_scene_hint_empty_context():
    """空场景上下文应返回空字符串。"""
    from inputmethod.agent.context_sensing import build_scene_hint_for_llm, SceneContext
    assert build_scene_hint_for_llm(SceneContext()) == ""


def test_p1_9_build_scene_hint_with_context():
    """有 hint 的场景应生成提示文本。"""
    from inputmethod.agent.context_sensing import build_scene_hint_for_llm, SceneContext
    ctx = SceneContext(
        app_name="Code.exe",
        window_title="main.py - Project",
        category="ide",
        hint="用户正在使用 VS Code",
    )
    hint = build_scene_hint_for_llm(ctx)
    assert "Code.exe" in hint
    assert "VS Code" in hint
    assert "场景感知" in hint


def test_p1_9_redact_window_title():
    """redact_window_title 应过滤路径信息。"""
    from inputmethod.agent.context_sensing import redact_window_title
    # Windows 路径
    redacted = redact_window_title("main.py - F:\\Users\\john\\project - Code")
    assert "F:\\Users\\john\\project" not in redacted
    assert "[PATH]" in redacted or "[USER]" in redacted

    # 空标题
    assert redact_window_title("") == ""


def test_p1_9_get_scene_context_no_crash():
    """get_scene_context 不应抛异常（即使底层 API 失败）。"""
    from inputmethod.agent.context_sensing import get_scene_context
    ctx = get_scene_context()  # 在测试环境中可能返回空
    assert isinstance(ctx.app_name, str)
    assert isinstance(ctx.window_title, str)


# ═══════════════════════════════════════════════════════════════
# P1-10: 隐私模式 — memory.py 持久化跳过
# ═══════════════════════════════════════════════════════════════

async def test_p1_10_persist_skipped_in_privacy_mode(tmp_path):
    """隐私模式启用时 persist_conversation 不应写入 memory。"""
    from evomap.adapters.file_memory import FileMemory
    from evomap.pipeline.memory import persist_conversation
    from evomap.pipeline import signal_logger

    mem = FileMemory(storage_path=tmp_path / "memory")
    await mem.initialize()

    # 启用隐私模式
    signal_logger.set_privacy_mode(True)
    try:
        await persist_conversation(mem, "s1", "secret", "secret_reply")
        # 验证未写入
        ctx = await mem.get_context("s1")
        assert ctx == ""
    finally:
        signal_logger.set_privacy_mode(False)


async def test_p1_10_persist_works_when_privacy_off(tmp_path):
    """隐私模式关闭时 persist_conversation 应正常写入。"""
    from evomap.adapters.file_memory import FileMemory
    from evomap.pipeline.memory import persist_conversation
    from evomap.pipeline import signal_logger

    mem = FileMemory(storage_path=tmp_path / "memory")
    await mem.initialize()

    signal_logger.set_privacy_mode(False)
    await persist_conversation(mem, "s2", "hello", "world")
    ctx = await mem.get_context("s2")
    assert "hello" in ctx
    assert "world" in ctx


def test_p1_10_config_privacy_mode(env_clean, tmp_config_dir, monkeypatch):
    """InputMethodConfig 应支持 PRIVACY_MODE 配置。"""
    from inputmethod.config import InputMethodConfig
    monkeypatch.setenv("PRIVACY_MODE", "true")
    cfg = InputMethodConfig(config_dir=tmp_config_dir)
    assert cfg.privacy_mode is True
    cfg.set_privacy_mode(False)
    assert cfg.privacy_mode is False


# ═══════════════════════════════════════════════════════════════
# P1-11: 历史记录 UI
# ═══════════════════════════════════════════════════════════════

def test_p1_11_history_panel_importable():
    """HistoryPanel 模块应可导入（需要 PyQt6）。"""
    pytest.importorskip("PyQt6")
    from inputmethod.ui.history_panel import HistoryPanel
    assert HistoryPanel is not None


def test_p1_11_history_panel_source_structure():
    """history_panel.py 源码应包含三标签页结构。"""
    project_root = Path(__file__).resolve().parent.parent
    hp_file = project_root / "inputmethod" / "ui" / "history_panel.py"
    content = hp_file.read_text(encoding="utf-8")
    assert "对话历史" in content
    assert "用户信号" in content
    assert "进化产物" in content
    assert "QTabWidget" in content


# ═══════════════════════════════════════════════════════════════
# P2-12: 人格市场（Gene 上传/搜索/安装）
# ═══════════════════════════════════════════════════════════════

def test_p2_12_persona_market_functions_exist():
    """evomap_hub 应提供人格市场四个函数。"""
    from inputmethod.agent import evomap_hub
    assert hasattr(evomap_hub, "_build_persona_gene")
    assert hasattr(evomap_hub, "upload_persona_gene")
    assert hasattr(evomap_hub, "search_persona_genes")
    assert hasattr(evomap_hub, "install_persona_gene")


def test_p2_12_build_persona_gene_structure():
    """_build_persona_gene 应生成正确的 Gene 信封结构。"""
    from inputmethod.agent.evomap_hub import _build_persona_gene

    gene = _build_persona_gene(
        persona_id="test_cat",
        name="测试猫娘",
        style_hint="句尾加喵",
        author="tester",
    )

    assert gene["asset_type"] == "Gene"
    assert gene["gene_type"] == "persona_definition"
    assert gene["persona_id"] == "test_cat"
    assert gene["name"] == "测试猫娘"
    assert gene["style_hint"] == "句尾加喵"
    assert gene["author"] == "tester"
    assert gene["tags"] == ["persona", "inputmethod", "test_cat"]

    # payload.content 应是 JSON 字符串，可解析回 persona 定义
    definition = json.loads(gene["payload"]["content"])
    assert definition["persona_id"] == "test_cat"
    assert definition["name"] == "测试猫娘"
    assert definition["style_hint"] == "句尾加喵"
    assert definition["version"] == "1.0.0"


async def test_p2_12_install_persona_gene_writes_local(tmp_path, monkeypatch):
    """install_persona_gene 应将 Hub 人格写入本地 personas.json。"""
    from inputmethod.agent import evomap_hub
    from inputmethod.config import InputMethodConfig

    # 准备临时 personas.json 路径
    custom_path = tmp_path / "personas.json"
    monkeypatch.setattr(InputMethodConfig, "_CUSTOM_PERSONAS_PATH", custom_path)

    # Mock fetch_asset_content 返回 persona 定义 JSON
    persona_def = {
        "persona_id": "hub_cool_cat",
        "name": "酷猫",
        "style_hint": "很酷的语气",
        "version": "1.0.0",
    }
    monkeypatch.setattr(
        evomap_hub,
        "fetch_asset_content",
        AsyncMock(return_value=json.dumps(persona_def, ensure_ascii=False)),
    )

    config = InputMethodConfig()
    local_id = await evomap_hub.install_persona_gene(
        "fake_asset_id", config=config,
    )

    # persona_id 已以 hub_ 开头，不再重复加前缀
    assert local_id == "hub_cool_cat"
    # 验证已写入 personas.json
    saved = json.loads(custom_path.read_text(encoding="utf-8"))
    assert "hub_cool_cat" in saved
    assert saved["hub_cool_cat"]["name"] == "酷猫"


async def test_p2_12_upload_without_credentials_returns_none(monkeypatch):
    """无 EvoMap 凭证时 upload_persona_gene 应返回 None。"""
    from inputmethod.agent import evomap_hub

    # Mock _load_credentials 返回 None
    monkeypatch.setattr(evomap_hub, "_load_credentials", lambda: None)
    result = await evomap_hub.upload_persona_gene("id", "name", "hint")
    assert result is None


# ═══════════════════════════════════════════════════════════════
# P2-13: 多 LLM provider — 补充验证所有 provider 预设完整性
# ═══════════════════════════════════════════════════════════════

def test_p2_13_all_llm_providers_have_preset(env_clean, tmp_config_dir):
    """所有 8 种 LLM provider 都应有预设。"""
    from inputmethod.config import InputMethodConfig
    cfg = InputMethodConfig(config_dir=tmp_config_dir)

    expected = {"openai", "deepseek", "qwen", "siliconflow", "ollama",
                "anthropic", "moonshot", "custom"}
    actual = set(cfg._LLM_PROVIDER_PRESETS.keys())
    assert actual == expected

    # 每个 preset 应有 base_url/model/label 三个字段
    for pid, preset in cfg._LLM_PROVIDER_PRESETS.items():
        assert "base_url" in preset, f"{pid} 缺少 base_url"
        assert "model" in preset, f"{pid} 缺少 model"
        assert "label" in preset, f"{pid} 缺少 label"


def test_p2_13_provider_switch_updates_env(env_clean, tmp_config_dir):
    """切换到每个 provider 后，llm_base_url/llm_model 应跟随变化。"""
    from inputmethod.config import InputMethodConfig
    cfg = InputMethodConfig(config_dir=tmp_config_dir)

    for pid in ["openai", "deepseek", "qwen", "siliconflow", "ollama",
                "anthropic", "moonshot"]:
        assert cfg.switch_llm_provider(pid) is True
        preset = cfg._LLM_PROVIDER_PRESETS[pid]
        # custom 之外，切换后 base_url/model 应为预设值
        assert cfg.llm_base_url == preset["base_url"]
        assert cfg.llm_model == preset["model"]


# ═══════════════════════════════════════════════════════════════
# P2-15: 数据导出
# ═══════════════════════════════════════════════════════════════

def test_p2_15_export_json_all(tmp_path):
    """export_all 应导出 JSON 格式全量数据。"""
    from inputmethod.tools.data_exporter import export_all

    # 准备测试数据
    memory_path = tmp_path / "memory"
    memory_path.mkdir(parents=True)

    # 写入一些信号数据
    signals_file = memory_path / "user_signals.jsonl"
    signals_file.write_text(
        json.dumps({"type": "candidate_selected", "label": "原话"}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    output = export_all(fmt="json", data_type="all", memory_path=str(memory_path))
    assert output is not None
    p = Path(output)
    assert p.exists()
    assert p.suffix == ".json"
    data = json.loads(p.read_text(encoding="utf-8"))
    assert "memory" in data
    assert "signals" in data
    assert "genes" in data
    assert len(data["signals"]["user_signals"]) == 1


def test_p2_15_export_markdown_signals(tmp_path):
    """export_all 应导出 Markdown 格式信号数据。"""
    from inputmethod.tools.data_exporter import export_all

    memory_path = tmp_path / "memory"
    memory_path.mkdir(parents=True)

    signals_file = memory_path / "user_signals.jsonl"
    signals_file.write_text(
        json.dumps({"type": "feedback_submitted", "feedback": "test"}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    output = export_all(fmt="markdown", data_type="signals", memory_path=str(memory_path))
    p = Path(output)
    assert p.exists()
    assert p.suffix == ".md"
    content = p.read_text(encoding="utf-8")
    assert "用户行为信号" in content
    assert "feedback_submitted" in content


def test_p2_15_export_memory_data_type(tmp_path):
    """export_all data_type=memory 应只导出对话记忆。"""
    from inputmethod.tools.data_exporter import export_all

    memory_path = tmp_path / "memory"
    sessions_dir = memory_path / "sessions"
    sessions_dir.mkdir(parents=True)

    # 写入 session 文件
    (sessions_dir / "s1.jsonl").write_text(
        json.dumps({"role": "user", "content": "hi"}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    output = export_all(fmt="json", data_type="memory", memory_path=str(memory_path))
    data = json.loads(Path(output).read_text(encoding="utf-8"))
    assert "sessions" in data
    assert "s1" in data["sessions"]


def test_p2_15_export_genes_data_type(tmp_path):
    """export_all data_type=genes 应导出进化产物。"""
    from inputmethod.tools.data_exporter import export_all

    memory_path = tmp_path / "memory"
    memory_path.mkdir(parents=True)

    # 写入 route_keywords.json
    (memory_path / "route_keywords.json").write_text(
        json.dumps({"openhuman_keywords": ["test"], "llm_keywords": [], "bad_keywords": []}),
        encoding="utf-8",
    )

    output = export_all(fmt="json", data_type="genes", memory_path=str(memory_path))
    data = json.loads(Path(output).read_text(encoding="utf-8"))
    assert data["route_keywords"] is not None
    assert data["route_keywords"]["openhuman_keywords"] == ["test"]


def test_p2_15_export_invalid_format_raises(tmp_path):
    """不支持的格式应抛 ValueError。"""
    from inputmethod.tools.data_exporter import export_all
    with pytest.raises(ValueError, match="不支持的格式"):
        export_all(fmt="xml", data_type="all", memory_path=str(tmp_path))


def test_p2_15_export_invalid_data_type_raises(tmp_path):
    """不支持的数据类型应抛 ValueError。"""
    from inputmethod.tools.data_exporter import export_all
    with pytest.raises(ValueError, match="不支持的数据类型"):
        export_all(fmt="json", data_type="unknown", memory_path=str(tmp_path))


def test_p2_15_export_creates_exports_dir(tmp_path):
    """export_all 应创建 exports/ 子目录。"""
    from inputmethod.tools.data_exporter import export_all

    memory_path = tmp_path / "memory"
    memory_path.mkdir(parents=True)

    export_all(fmt="json", data_type="all", memory_path=str(memory_path))
    assert (memory_path / "exports").is_dir()


# ═══════════════════════════════════════════════════════════════
# P1-7 补充: app.py 流式转写集成（源码级验证，不实例化 PyQt6）
# ═══════════════════════════════════════════════════════════════

def test_p1_7_app_has_streaming_methods():
    """InputMethodApp 应包含流式转写相关方法。"""
    project_root = Path(__file__).resolve().parent.parent
    app_file = project_root / "inputmethod" / "app.py"
    content = app_file.read_text(encoding="utf-8")
    assert "_start_streaming_recognition" in content
    assert "_stop_streaming_recognition" in content
    assert "_on_streaming_tick" in content
    assert "_do_partial_recognize" in content
    assert "_on_partial_recognize_done" in content


def test_p1_7_app_streaming_integrated_with_recording():
    """录音流程应集成流式转写启停。"""
    project_root = Path(__file__).resolve().parent.parent
    app_file = project_root / "inputmethod" / "app.py"
    content = app_file.read_text(encoding="utf-8")
    # 录音开始时应启动流式
    assert "_start_streaming_recognition()" in content
    # 录音停止时应停止流式
    assert "_stop_streaming_recognition()" in content


# ═══════════════════════════════════════════════════════════════
# P1-11 补充: app.py CLI 命令集成
# ═══════════════════════════════════════════════════════════════

def test_app_cli_commands_integrated():
    """app.py 应包含所有新增 CLI 命令分支。"""
    project_root = Path(__file__).resolve().parent.parent
    app_file = project_root / "inputmethod" / "app.py"
    content = app_file.read_text(encoding="utf-8")
    # 隐私模式命令
    assert "/privacy" in content
    # 方言切换命令
    assert "/dialect" in content
    # LLM provider 命令
    assert "/llm" in content
    # 数据导出命令
    assert "/export" in content
    # 历史面板命令
    assert "/history" in content
    # 人格市场命令
    assert "/persona" in content
    assert "market" in content
