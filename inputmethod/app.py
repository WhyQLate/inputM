"""AI 输入法 Agent — 主应用入口。

管理所有子模块的生命周期，协调语音输入、候选生成、候选栏 UI、
文本注入、CLI 终端、桌宠和系统托盘之间的交互。

架构：
    - PyQt6 事件循环作为主循环（UI 线程）
    - 独立线程运行 asyncio 事件循环（LLM/STT/记忆等异步操作）
    - UI 线程通过 asyncio.run_coroutine_threadsafe 调用异步方法
    - 信号槽机制连接 UI 事件与业务逻辑
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

from inputmethod.config import InputMethodConfig

if TYPE_CHECKING:
    pass

logger = logging.getLogger("inputmethod.app")


# ========== 单实例锁 ==========
# 使用 OS 级文件锁防止多个 inputmethod 实例同时运行。
# 进程崩溃/被杀时锁自动释放，无需手动清理 PID 文件，无 PID 复用误判。

_SINGLETON_LOCK_PATH = Path.home() / ".inputmethod" / "singleton.lock"


def _acquire_singleton_lock():
    """获取单实例文件锁。

    Returns:
        文件描述符（int），需在退出时通过 _release_singleton_lock 释放。
        获取失败返回 None。
    """
    try:
        _SINGLETON_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(_SINGLETON_LOCK_PATH), os.O_CREAT | os.O_RDWR, 0o644)
        # 写入当前 PID 用于诊断（锁本身由 OS 保证互斥，不依赖 PID 检测）
        try:
            os.write(fd, f"{os.getpid()}\n".encode())
            os.ftruncate(fd, len(f"{os.getpid()}\n"))
        except OSError:
            pass
        # 非阻塞独占锁
        if sys.platform == "win32":
            import msvcrt
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            except OSError:
                os.close(fd)
                return None
        else:
            import fcntl
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                os.close(fd)
                return None
        return fd
    except Exception as e:
        logger.error("获取单实例锁失败: %s", e)
        return None


def _release_singleton_lock(fd):
    """释放单实例文件锁。"""
    if fd is None:
        return
    try:
        if sys.platform == "win32":
            import msvcrt
            try:
                # Windows: 先解锁再关闭
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        # Unix: flock 在 close(fd) 时自动释放
        os.close(fd)
    except Exception:
        pass


class _AsyncSignalRelay:
    """跨线程信号中继 — 使用 Qt 信号槽安全地从异步线程更新 UI。

    在 _init_qt_app 后初始化，确保 QApplication 已存在。
    """

    def __init__(self):
        from PyQt6.QtCore import QObject, pyqtSignal

        class _Relay(QObject):
            cli_reply_ready = pyqtSignal(str)
            candidates_ready = pyqtSignal(object)
            candidate_added = pyqtSignal(object)  # 流式追加单个候选
            candidate_updated = pyqtSignal(str)   # 更新最后一个候选的文本
            clear_extra_candidates = pyqtSignal() # 清除除第一个外的候选
            op_result_ready = pyqtSignal(str, str)
            pet_state_changed = pyqtSignal(str)

        self._relay = _Relay()
        self.cli_reply_ready = self._relay.cli_reply_ready
        self.candidates_ready = self._relay.candidates_ready
        self.candidate_added = self._relay.candidate_added
        self.candidate_updated = self._relay.candidate_updated
        self.clear_extra_candidates = self._relay.clear_extra_candidates
        self.op_result_ready = self._relay.op_result_ready
        self.pet_state_changed = self._relay.pet_state_changed


class AsyncLoopThread:
    """在独立线程中运行 asyncio 事件循环。"""

    def __init__(self):
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()

    def start(self):
        """启动事件循环线程。"""
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, daemon=True, name="async-loop")
        self._thread.start()
        self._ready.wait(timeout=5.0)

    def _run(self):
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        self._ready.set()
        self._loop.run_forever()

    def stop(self):
        """停止事件循环线程。"""
        if self._loop and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._loop.stop)
        if self._thread:
            self._thread.join(timeout=3.0)

    def run_coroutine(self, coro):
        """从 UI 线程提交协程到异步线程执行。

        Returns:
            asyncio.Future，可通过 future.result() 阻塞等待结果。
        """
        if self._loop is None:
            raise RuntimeError("异步事件循环未启动")
        return asyncio.run_coroutine_threadsafe(coro, self._loop)

    @property
    def loop(self) -> asyncio.AbstractEventLoop | None:
        return self._loop


class _DummyOpenHuman:
    """OpenHuman 不可用时的空操作替身。

    让 EvolutionConsumer 仍能工作（进化产物写入本地文件），
    所有 RPC 调用静默失败。
    """

    async def get_config(self):
        return {}

    async def get_client_config(self):
        return {}

    async def health_check(self):
        return False

    async def get_version(self):
        return "unknown"

    async def send_message(self, *args, **kwargs):
        raise RuntimeError("OpenHuman not available")

    async def close(self):
        pass


class InputMethodApp:
    """AI 输入法主应用。

    管理所有子模块的生命周期和交互流程。

    使用示例::

        app = InputMethodApp()
        app.run()  # 进入 PyQt6 主事件循环
    """

    def __init__(self, config: InputMethodConfig | None = None):
        self._config = config or InputMethodConfig()
        self._async_loop = AsyncLoopThread()
        self._singleton_lock_fd = None  # 单实例锁文件描述符

        # 子模块实例（延迟初始化）
        self._stt_engine = None
        self._llm = None  # LLMAdapter
        self._memory = None  # FileMemory
        self._candidate_gen = None
        self._agent_ops = None
        self._text_injector = None
        self._hotkey_mgr = None
        self._openhuman = None       # OpenHuman 智能体适配器
        self._evolution_mgr = None   # Evolver 自进化管理器
        self._route_evolver = None   # 路由进化器（纯 Python）
        self._route_evolve_task = None  # 路由进化后台任务

        # UI 组件（延迟初始化）
        self._qt_app = None
        self._pet_window = None
        self._candidate_bar = None
        self._cli_terminal = None
        self._tray_icon = None
        self._signal_relay = None  # 跨线程信号中继

        # 状态
        self._recording = False
        self._session_id = "inputmethod_default"
        # CLI 终端的 OpenHuman thread_id：每次启动生成新的，避免会话历史累积
        # （固定 thread_id 会导致上下文膨胀，LLM 推理变慢，最终超时）
        import time as _time
        self._cli_thread_id = f"cli_{self._session_id}_{int(_time.time())}"
        self._running = False
        self._voice_mode = "normal"  # "normal" 或 "feedback"
        # 人格补正上下文：用于意见反馈模式
        self._last_original_text: str = ""       # 上次语音输入的原话
        self._last_correction: str = ""          # 上次生成的人格补正文本

    def run(self):
        """启动应用，进入主事件循环。"""
        logging.basicConfig(
            level=logging.INFO,
            format="[%(asctime)s] [%(name)s] %(levelname)s: %(message)s",
            datefmt="%H:%M:%S",
        )

        # 0. 单实例锁 — 防止多个 inputmethod 进程同时运行
        # （争抢快捷键/托盘/桌宠，evolver 子进程虽自带 Singleton Guard 但 Python 主进程没有）
        self._singleton_lock_fd = _acquire_singleton_lock()
        if self._singleton_lock_fd is None:
            logger.error(
                "AI 输入法已在运行（单实例锁 %s 被占用），本次启动退出。",
                _SINGLETON_LOCK_PATH,
            )
            print(
                f"[inputmethod] 已有实例在运行（锁文件: {_SINGLETON_LOCK_PATH}）。"
                "如需启动新实例，请先关闭已运行的实例。",
                file=sys.stderr,
            )
            sys.exit(1)

        logger.info("AI 输入法 Agent 启动中...")

        # 1. 启动异步事件循环线程
        self._async_loop.start()
        logger.info("异步事件循环已启动")

        # 2. 初始化异步子模块（在异步线程中执行）
        init_future = self._async_loop.run_coroutine(self._init_async_modules())
        try:
            init_future.result(timeout=90.0)  # 等待初始化完成（FunASR 导入较慢）
        except Exception as e:
            logger.error("异步模块初始化失败: %s: %s", type(e).__name__, e, exc_info=True)

        # 3. 初始化 PyQt6 和 UI
        self._init_qt_app()
        self._init_ui()
        self._init_hotkeys()

        # 4. 启动桌宠
        self._pet_window.show()
        logger.info("AI 输入法 Agent 已启动，桌宠已显示")
        logger.info("快捷键: %s 语音输入, %s 快速唤起",
                     self._config.voice_hotkey, self._config.quick_hotkey)

        self._running = True
        # 5. 进入 PyQt6 主事件循环
        exit_code = self._qt_app.exec()

        # 6. 退出清理
        self._shutdown()
        sys.exit(exit_code)

    # ========== 异步模块初始化 ==========

    async def _init_async_modules(self):
        """初始化所有异步子模块（在异步线程中执行）。"""
        # STT 引擎（支持 funasr / whisper，自动检测）
        try:
            from inputmethod.stt.engine import create_stt_engine
            self._stt_engine = create_stt_engine(self._config)
            engine_type = type(self._stt_engine).__name__
            logger.info(
                "STT 引擎已初始化（%s, model=%s）",
                engine_type,
                self._config.stt_model,
            )
            # 后台预加载模型，避免首次录音卡顿（FunASR 首次加载约 50 秒）
            import threading
            def _preload_stt():
                try:
                    self._stt_engine.preload()
                    logger.info("STT 模型预加载完成")
                except Exception as e:
                    logger.warning("STT 模型预加载失败: %s", e)
            threading.Thread(target=_preload_stt, daemon=True, name="stt-preload").start()
        except Exception as e:
            logger.warning("STT 引擎不可用: %s（%s），语音输入功能降级", type(e).__name__, e)

        # LLM 适配器
        llm_available = False
        try:
            from evomap.adapters.llm_adapter import LLMAdapter
            self._llm = LLMAdapter(
                api_key=self._config.llm_api_key,
                base_url=self._config.llm_base_url,
                model=self._config.llm_model,
                timeout=self._config.llm_timeout,
            )
            # 健康检查
            if await self._llm.health_check():
                llm_available = True
                logger.info("LLM 服务已连接: %s model=%s",
                           self._config.llm_base_url, self._config.llm_model)
            else:
                logger.warning("LLM 服务不可用，请检查 API_KEY 和 BASE_URL 配置")
        except Exception as e:
            logger.warning("LLM 适配器初始化失败: %s", e)

        # 文件记忆系统
        try:
            from evomap.adapters.file_memory import FileMemory
            self._memory = FileMemory(
                storage_path=self._config.memory_storage_path,
            )
            await self._memory.initialize()
            logger.info("文件记忆系统已初始化: %s", self._config.memory_storage_path)
        except Exception as e:
            logger.warning("记忆系统初始化失败: %s，记忆功能降级", e)
            self._memory = None

        # 候选生成器
        if self._llm is not None:
            # 初始化 OpenHuman 智能体适配器（可选）
            openhuman_adapter = None
            if self._config.openhuman_enabled and self._config.openhuman_auth_token:
                try:
                    from evomap.adapters.openhuman_adapter import OpenHumanAdapter
                    openhuman_adapter = OpenHumanAdapter(
                        base_url=self._config.openhuman_base_url,
                        auth_token=self._config.openhuman_auth_token,
                    )
                    # 健康检查
                    if await openhuman_adapter.health_check():
                        version = await openhuman_adapter.get_version()
                        logger.info(
                            "OpenHuman 智能体已连接: %s version=%s",
                            self._config.openhuman_base_url, version,
                        )
                        # 从 .env 同步 LLM/搜索/记忆/Agent 指令配置到 OpenHuman
                        # 确保用户修改 config/.env 后 OpenHuman 自动应用
                        try:
                            await openhuman_adapter.sync_config_from_env(
                                llm_api_key=self._config.llm_api_key,
                                llm_base_url=self._config.llm_base_url,
                                llm_model=self._config.llm_model,
                            )
                        except Exception as e:
                            logger.warning("OpenHuman 配置同步失败: %s", e)
                    else:
                        logger.warning(
                            "OpenHuman 服务不可用: %s，Agent 操作功能降级",
                            self._config.openhuman_base_url,
                        )
                        openhuman_adapter = None
                except Exception as e:
                    logger.warning("OpenHuman 适配器初始化失败: %s", e)
                    openhuman_adapter = None
            elif self._config.openhuman_enabled:
                logger.info(
                    "OpenHuman 已启用但未找到 AUTH_TOKEN "
                    "（环境变量 OPENHUMAN_AUTH_TOKEN 和 ~/.openhuman/core.token 均未设置），"
                    "Agent 操作功能降级"
                )

            self._openhuman = openhuman_adapter

            try:
                from inputmethod.agent.candidates import CandidateGenerator
                self._candidate_gen = CandidateGenerator(
                    llm=self._llm,
                    memory=self._memory,
                    config=self._config,
                    openhuman=openhuman_adapter,
                )
                logger.info("候选生成器已初始化")
            except Exception as e:
                logger.warning("候选生成器初始化失败: %s", e)

            # Agent 操作处理器
            try:
                from inputmethod.agent.ops import AgentOps
                self._agent_ops = AgentOps(self._llm)
            except Exception as e:
                logger.warning("Agent 操作处理器初始化失败: %s", e)

        # Evolver 自进化（可选）
        if self._config.evolver_enabled and self._config.evolver_path:
            try:
                from evomap.adapters.evolver_adapter import EvolverAdapter
                from evomap.evolution.consumer import EvolutionConsumer
                from evomap.evolution.manager import EvolutionManager

                evolver = EvolverAdapter(
                    evolver_path=self._config.evolver_path,
                    memory_dir=self._config.memory_storage_path,
                    strategy=self._config.evolver_strategy,
                    a2a_hub_url=self._config.a2a_hub_url,
                )
                # EvolutionConsumer 需要 OpenHuman 适配器来应用进化产物
                consumer_oh = self._openhuman
                if consumer_oh is None:
                    logger.warning("Evolver 启用但 OpenHuman 不可用，进化产物将写入本地文件")
                consumer = EvolutionConsumer(
                    oh=consumer_oh or _DummyOpenHuman(),
                    skills_dir="data/skills",
                )
                self._evolution_mgr = EvolutionManager(
                    evolver=evolver,
                    consumer=consumer,
                    poll_interval=self._config.evolver_poll_interval,
                )
                started = await self._evolution_mgr.start()
                if started:
                    logger.info("Evolver 自进化已启动: strategy=%s", self._config.evolver_strategy)
                else:
                    logger.info("Evolver 自进化已降级（Node.js 或 Evolver 不可用）")
            except Exception as e:
                logger.warning("Evolver 自进化初始化失败: %s", e)
                self._evolution_mgr = None

        # 路由进化器（纯 Python，不依赖 Node.js）
        # 分析路由日志，进化路由关键词，避免重复误判
        try:
            from evomap.pipeline.route_evolver import RouteEvolver
            self._route_evolver = RouteEvolver(
                memory_dir=self._config.memory_storage_path,
            )
            # 启动时运行一次进化
            evolved = self._route_evolver.evolve()
            stats = evolved.get("stats", {})
            if stats.get("total_routes", 0) > 0:
                logger.info(
                    "路由进化完成: %d 条记录, %d 误判, 移除 %d 关键词",
                    stats.get("total_routes", 0),
                    stats.get("misroutes", 0),
                    stats.get("keywords_removed", 0),
                )
            # 启动后台定期进化任务（每 5 分钟）
            self._route_evolve_task = asyncio.create_task(
                self._route_evolve_loop()
            )
        except Exception as e:
            logger.warning("路由进化器初始化失败: %s", e)
            self._route_evolver = None

        # 文本注入器
        try:
            from inputmethod.input.injector import TextInjector
            self._text_injector = TextInjector()
            if not self._text_injector.available:
                logger.warning("文本注入器不可用（缺少 pyperclip 或 keyboard）")
        except Exception as e:
            logger.warning("文本注入器初始化失败: %s", e)
            self._text_injector = None

        # 桌宠状态
        if not llm_available:
            self._set_pet_state_safe("offline")

    # ========== PyQt6 初始化 ==========

    def _init_qt_app(self):
        """初始化 PyQt6 应用。"""
        from PyQt6.QtWidgets import QApplication
        self._qt_app = QApplication.instance() or QApplication(sys.argv)
        self._qt_app.setQuitOnLastWindowClosed(False)  # 关闭窗口不退出应用

        # 初始化跨线程信号中继
        self._signal_relay = _AsyncSignalRelay()
        self._signal_relay.cli_reply_ready.connect(self._show_cli_reply)
        self._signal_relay.candidates_ready.connect(self._show_candidates)
        self._signal_relay.candidate_added.connect(self._append_candidate)
        self._signal_relay.candidate_updated.connect(self._update_last_candidate)
        self._signal_relay.clear_extra_candidates.connect(self._clear_extra_candidates)
        self._signal_relay.op_result_ready.connect(
            lambda result, label: self._inject_and_store(result, label)
        )
        self._signal_relay.pet_state_changed.connect(self._on_pet_state_changed)

        # 初始化快捷键管理器并安装到 QApplication
        from inputmethod.hotkey.manager import HotkeyManager
        self._hotkey_mgr = HotkeyManager()
        self._hotkey_mgr.install(self._qt_app)

    def _init_ui(self):
        """初始化所有 UI 组件。"""
        from inputmethod.ui.pet import PetWindow
        from inputmethod.ui.candidate_bar import CandidateBar
        from inputmethod.ui.cli_terminal import CLITerminal
        from inputmethod.ui.tray import TrayIcon

        # 桌宠
        self._pet_window = PetWindow(pet_size=self._config.pet_size)
        self._pet_window.double_clicked.connect(self._on_pet_double_clicked)

        # 候选栏
        self._candidate_bar = CandidateBar()
        self._candidate_bar.selected.connect(self._on_candidate_selected)
        self._candidate_bar.cancelled.connect(self._on_candidate_cancelled)
        self._candidate_bar.resubmitted.connect(self._on_candidate_resubmitted)

        # CLI 终端
        self._cli_terminal = CLITerminal()
        self._cli_terminal.message_sent.connect(self._on_cli_message_sent)
        self._cli_terminal.fill_clicked.connect(self._on_cli_fill_clicked)

        # 系统托盘
        self._tray_icon = TrayIcon()
        self._tray_icon.quit_clicked.connect(self._quit)
        self._tray_icon.show_pet_clicked.connect(self._pet_window.show)
        self._tray_icon.hide_pet_clicked.connect(self._pet_window.hide)
        self._tray_icon.show()

    def _init_hotkeys(self):
        """注册全局快捷键。"""
        if not self._hotkey_mgr.available:
            logger.warning("全局快捷键不可用，请使用桌宠右键菜单")
            return

        # 语音输入快捷键：切换模式（按一次开始录音，再按一次停止并识别）
        self._hotkey_mgr.register(
            self._config.voice_hotkey,
            self._on_voice_hotkey_toggle,
            trigger="press",
        )

        # 快速唤起快捷键
        self._hotkey_mgr.register(
            self._config.quick_hotkey,
            self._on_quick_hotkey,
            trigger="press",
        )

        logger.info("全局快捷键已注册")

    # ========== 语音输入流程 ==========

    def _on_voice_hotkey_toggle(self):
        """语音快捷键切换：未录音时开始录音，录音中时停止并识别。

        模式判断：
            - 候选栏可见且有上次补正 → 意见反馈模式
            - 否则 → 正常语音输入模式
        """
        if self._recording:
            self._on_voice_hotkey_up()
        else:
            self._on_voice_hotkey_down()

    def _on_voice_hotkey_down(self):
        """语音快捷键按下：开始录音，并判断输入模式。"""
        if self._recording:
            return
        if self._stt_engine is None:
            logger.warning("STT 引擎不可用，无法录音")
            return

        # 判断模式：候选栏可见且有上次原话 → 意见反馈模式
        if (
            self._candidate_bar is not None
            and self._candidate_bar.isVisible()
            and self._last_original_text
        ):
            self._voice_mode = "feedback"
            logger.info("进入意见反馈模式")
        else:
            self._voice_mode = "normal"

        self._recording = True
        self._set_pet_state_safe("listening")
        logger.info("开始录音... (mode=%s)", self._voice_mode)

        try:
            self._stt_engine.start_recording()
        except Exception as e:
            logger.error("录音启动失败: %s", e)
            self._recording = False
            self._set_pet_state_safe("idle")

    def _on_voice_hotkey_up(self):
        """语音快捷键松开：停止录音并识别。"""
        if not self._recording:
            return
        self._recording = False
        self._set_pet_state_safe("thinking")
        logger.info("停止录音，开始识别...")

        try:
            self._stt_engine.stop_recording()
        except Exception as e:
            logger.error("停止录音失败: %s", e)
            self._set_pet_state_safe("idle")
            return

        # 根据模式选择处理流程
        if self._voice_mode == "feedback":
            future = self._async_loop.run_coroutine(self._process_feedback_streaming())
        else:
            future = self._async_loop.run_coroutine(self._process_voice_input_streaming())
        future.add_done_callback(self._on_voice_process_done)

    async def _process_voice_input_streaming(self):
        """正常语音输入流式处理：STT → 显示原话 → 流式生成人格补正。

        流程：
            1. STT 识别得到文本
            2. 立即显示原话候选（候选栏弹出）
            3. 添加占位"人格补正"候选
            4. 流式调用 LLM，逐步更新人格补正文本（打字机效果）
        """
        # 1. STT 识别
        try:
            text = self._stt_engine.recognize()
        except Exception as e:
            logger.error("STT 识别失败: %s", e)
            return None

        if not text or not text.strip():
            logger.warning("STT 识别结果为空")
            return None

        logger.info("STT 识别结果: %s", text)

        from inputmethod.agent.candidates import Candidate

        # 2. 立即显示原话候选（候选栏弹出）
        self._signal_relay.candidates_ready.emit(
            [Candidate(text=text, label="原话")]
        )
        # 保存原话用于意见反馈
        self._last_original_text = text
        self._last_correction = ""

        # 3. 添加占位人格补正候选
        if self._candidate_gen is not None:
            self._signal_relay.candidate_added.emit(
                Candidate(text="…", label="人格补正")
            )

            # 4. 流式生成人格补正，逐步更新
            accumulated = ""
            try:
                async for chunk in self._candidate_gen.generate_persona_correction_stream(
                    text, self._session_id,
                    on_progress=self._on_candidate_progress,
                ):
                    accumulated += chunk
                    self._signal_relay.candidate_updated.emit(accumulated)
            except Exception as e:
                logger.error("流式人格补正生成失败: %s", e)

            # 保存补正结果用于意见反馈
            self._last_correction = accumulated.strip()

            # 存储对话记录到 memory
            if self._last_correction and self._memory is not None:
                try:
                    from evomap.pipeline.memory import persist_conversation
                    await persist_conversation(
                        self._memory, self._session_id,
                        user_msg=text,
                        assistant_reply=self._last_correction,
                    )
                    logger.debug("对话记录已存入 memory")
                except Exception as e:
                    logger.debug("存储对话记录失败: %s", e)

        return None

    async def _process_feedback_streaming(self):
        """意见反馈流式处理：STT 识别意见 → 清除其他候选 → 显示意见 → 重新生成补正。

        流程：
            1. STT 识别意见文本
            2. 清除候选栏除原话外的所有候选
            3. 添加"意见"行显示用户意见
            4. 添加占位"人格补正"候选
            5. 流式调用 LLM（带意见和上次补正），逐步更新
        """
        # 1. STT 识别意见
        try:
            feedback = self._stt_engine.recognize()
        except Exception as e:
            logger.error("STT 识别失败: %s", e)
            return None

        if not feedback or not feedback.strip():
            logger.warning("意见识别结果为空")
            return None

        logger.info("意见反馈: %s", feedback)

        from inputmethod.agent.candidates import Candidate

        # 2. 清除除原话外的所有候选
        self._signal_relay.clear_extra_candidates.emit()

        # 3. 添加"意见"行
        self._signal_relay.candidate_added.emit(
            Candidate(text=feedback, label="意见")
        )

        # 4. 添加占位人格补正候选
        if self._candidate_gen is not None:
            self._signal_relay.candidate_added.emit(
                Candidate(text="…", label="人格补正")
            )

            # 5. 流式生成根据意见的补正
            accumulated = ""
            try:
                async for chunk in self._candidate_gen.generate_persona_correction_stream(
                    self._last_original_text,
                    self._session_id,
                    feedback=feedback,
                    previous_correction=self._last_correction,
                    on_progress=self._on_candidate_progress,
                ):
                    accumulated += chunk
                    self._signal_relay.candidate_updated.emit(accumulated)
            except Exception as e:
                logger.error("流式人格补正生成失败: %s", e)

            # 更新补正结果
            self._last_correction = accumulated.strip()

            # 存储意见反馈记录到 memory（包含原话和意见上下文）
            if self._last_correction and self._memory is not None:
                try:
                    from evomap.pipeline.memory import persist_conversation
                    # 将意见和补正结果存入 memory，供 Evolver 分析
                    feedback_record = (
                        f"[意见反馈] 原话: {self._last_original_text} | "
                        f"意见: {feedback} | 补正: {self._last_correction}"
                    )
                    await persist_conversation(
                        self._memory, self._session_id,
                        user_msg=feedback,
                        assistant_reply=self._last_correction,
                    )
                    logger.debug("意见反馈记录已存入 memory")
                except Exception as e:
                    logger.debug("存储意见反馈记录失败: %s", e)

            # 记录意见反馈信号（供 Evolver 进化人设风格）
            try:
                from evomap.pipeline.signal_logger import log_feedback_submitted
                log_feedback_submitted(
                    feedback=feedback,
                    original=self._last_original_text,
                    correction=self._last_correction,
                    session_id=self._session_id,
                )
            except Exception:
                pass

            # 将意见反馈同步到 SharedBridge（供 OpenHuman 读取）
            try:
                from evomap.pipeline.shared_bridge import SharedBridge
                bridge = SharedBridge()
                bridge.add_user_preference(
                    f"意见反馈: {feedback[:100]}（原话: {self._last_original_text[:50]}）"
                )
            except Exception:
                pass

        return None

    def _on_voice_process_done(self, future):
        """语音处理完成的回调（在异步线程中调用，恢复桌宠状态）。"""
        try:
            future.result()
        except Exception as e:
            logger.error("语音处理异常: %s", e)
        # 流式输出过程中桌宠保持 thinking 状态，完成后恢复 idle
        self._signal_relay.pet_state_changed.emit("idle")

    def _show_candidates(self, candidates):
        """在光标位置显示候选栏（接收 candidates_ready 信号）。"""
        if not candidates:
            return

        # 获取鼠标位置作为候选栏弹出位置
        from PyQt6.QtGui import QCursor
        pos = QCursor.pos()
        self._candidate_bar.show_at(pos.x(), pos.y() + 20, candidates)

    def _append_candidate(self, candidate):
        """向已显示的候选栏追加一个候选项（接收 candidate_added 信号）。"""
        if candidate is None:
            return
        self._candidate_bar.add_candidate(candidate)

    def _update_last_candidate(self, text):
        """更新最后一个候选项的文本（接收 candidate_updated 信号，打字机效果）。"""
        self._candidate_bar.update_last_candidate(text)

    def _on_candidate_progress(self, text: str):
        """Agent 执行进度回调：在占位候选位置显示简单进度文本。

        在 OpenHuman/LLM 工具执行期间被调用，进度文本通过 candidate_updated
        信号显示在占位候选上；当实际流式内容开始到达后会自动覆盖进度文本。
        """
        self._signal_relay.candidate_updated.emit(text)

    def _clear_extra_candidates(self):
        """清除除第一个候选外的所有候选（接收 clear_extra_candidates 信号）。"""
        self._candidate_bar.clear_except_first()

    def _on_candidate_selected(self, text: str, label: str):
        """用户选择了某个候选。"""
        logger.info("候选已选择: label=%s text=%s", label, text[:50])

        # 记录用户行为信号（供 Evolver 进化人设偏好）
        try:
            from evomap.pipeline.signal_logger import log_candidate_selected
            log_candidate_selected(
                label=label,
                original=self._last_original_text or text,
                selected=text,
                session_id=self._session_id,
            )
        except Exception:
            pass

        # 清除意见反馈上下文（候选栏即将关闭）
        self._last_original_text = ""
        self._last_correction = ""

        # 如果是操作项，执行操作
        if label == "操作" and self._agent_ops is not None:
            future = self._async_loop.run_coroutine(self._execute_op(text))
            future.add_done_callback(lambda f: self._on_op_done(f, text))
            self._set_pet_state_safe("thinking")
            return

        # 普通候选：注入文本 + 记忆存储
        self._inject_and_store(text, label)

    def _on_candidate_cancelled(self):
        """用户取消候选选择。"""
        logger.info("候选选择已取消")
        # 记录用户行为信号
        try:
            from evomap.pipeline.signal_logger import log_candidate_cancelled
            log_candidate_cancelled(session_id=self._session_id)
        except Exception:
            pass
        # 清除意见反馈上下文
        self._last_original_text = ""
        self._last_correction = ""

    def _on_candidate_resubmitted(self, text: str):
        """候选项编辑后按 Enter：将编辑文本作为意见重新提交。

        效果等同于重新语音输入意见（ctrl+alt+v → 语音 → ctrl+alt+v），
        但跳过 STT 步骤，直接用编辑后的文本作为 feedback。
        """
        logger.info("候选项编辑后重新提交意见: %s", text[:50])
        if not text.strip():
            return
        # 需要有原话上下文才能重新生成补正
        if not self._last_original_text:
            logger.warning("无原话上下文，无法重新提交意见")
            return
        # 异步处理重新提交的意见
        future = self._async_loop.run_coroutine(
            self._process_resubmitted_feedback(text)
        )
        future.add_done_callback(self._on_voice_process_done)

    async def _process_resubmitted_feedback(self, feedback: str):
        """处理编辑后重新提交的意见（跳过 STT，直接生成补正）。

        流程类似 _process_feedback_streaming，但不需要 STT 识别：
            1. 清除除原话外的所有候选
            2. 添加"意见"行显示编辑后的文本
            3. 添加占位"人格补正"候选
            4. 流式生成补正
        """
        from inputmethod.agent.candidates import Candidate

        # 1. 清除除原话外的所有候选
        self._signal_relay.clear_extra_candidates.emit()

        # 2. 添加"意见"行
        self._signal_relay.candidate_added.emit(
            Candidate(text=feedback, label="意见")
        )

        # 3. 添加占位人格补正候选
        if self._candidate_gen is not None:
            self._signal_relay.candidate_added.emit(
                Candidate(text="…", label="人格补正")
            )

            # 4. 流式生成根据意见的补正
            accumulated = ""
            try:
                async for chunk in self._candidate_gen.generate_persona_correction_stream(
                    self._last_original_text,
                    self._session_id,
                    feedback=feedback,
                    previous_correction=self._last_correction,
                    on_progress=self._on_candidate_progress,
                ):
                    accumulated += chunk
                    self._signal_relay.candidate_updated.emit(accumulated)
            except Exception as e:
                logger.error("流式人格补正生成失败: %s", e)

            # 更新补正结果
            self._last_correction = accumulated.strip()

            # 存储意见反馈记录到 memory
            if self._last_correction and self._memory is not None:
                try:
                    from evomap.pipeline.memory import persist_conversation
                    await persist_conversation(
                        self._memory, self._session_id,
                        user_msg=feedback,
                        assistant_reply=self._last_correction,
                    )
                except Exception as e:
                    logger.debug("存储意见反馈记录失败: %s", e)

            # 记录意见反馈信号
            try:
                from evomap.pipeline.signal_logger import log_feedback_submitted
                log_feedback_submitted(
                    feedback=feedback,
                    original=self._last_original_text,
                    correction=self._last_correction,
                    session_id=self._session_id,
                )
            except Exception:
                pass

        return None

    def _inject_and_store(self, text: str, label: str):
        """注入文本到焦点窗口，并存储对话记忆。"""
        # 注入文本
        if self._text_injector is not None:
            try:
                self._text_injector.inject(text)
            except Exception as e:
                logger.error("文本注入失败: %s", e)

        # 记忆存储（异步）
        if self._memory is not None:
            from evomap.pipeline.memory import persist_conversation
            self._async_loop.run_coroutine(
                persist_conversation(
                    self._memory,
                    self._session_id,
                    text,  # 用户选择的文本作为"用户消息"
                    text,  # 同一文本作为"助手回复"（输入法场景）
                    auto_archive_threshold=self._config.auto_archive_threshold,
                )
            )

    async def _execute_op(self, op_text: str) -> str:
        """执行 Agent 操作。"""
        if self._agent_ops is None:
            return ""
        return await self._agent_ops.execute(op_text)

    def _on_op_done(self, future, original_text: str):
        """操作执行完成的回调。"""
        try:
            result = future.result()
        except Exception as e:
            logger.error("操作执行失败: %s", e)
            result = ""

        # 通过信号中继在 UI 线程中更新
        if result:
            self._signal_relay.op_result_ready.emit(result, "操作结果")
        self._signal_relay.pet_state_changed.emit("idle")

    # ========== 快速唤起 ==========

    def _on_quick_hotkey(self):
        """快速唤起快捷键：直接弹出候选栏（跳过语音）。"""
        from PyQt6.QtWidgets import QInputDialog
        from PyQt6.QtCore import QTimer

        # 使用输入对话框获取文本
        QTimer.singleShot(0, self._show_quick_input)

    def _show_quick_input(self):
        """显示快速输入对话框。"""
        from PyQt6.QtWidgets import QInputDialog

        text, ok = QInputDialog.getText(
            None,
            "AI 输入法",
            "输入文本，AI 将生成候选：",
        )
        if not ok or not text.strip():
            return

        # 在异步线程中流式生成候选
        self._set_pet_state_safe("thinking")
        future = self._async_loop.run_coroutine(self._generate_from_text_streaming(text))
        future.add_done_callback(self._on_voice_process_done)

    async def _generate_from_text_streaming(self, text: str):
        """从文本流式生成候选（跳过 STT）。

        与语音输入流式流程一致：先显示原话，再流式生成人格补正。
        """
        from inputmethod.agent.candidates import Candidate

        # 1. 立即显示原话候选
        self._signal_relay.candidates_ready.emit(
            [Candidate(text=text, label="原话")]
        )
        self._last_original_text = text
        self._last_correction = ""

        # 2. 添加占位人格补正候选
        if self._candidate_gen is not None:
            self._signal_relay.candidate_added.emit(
                Candidate(text="…", label="人格补正")
            )

            # 3. 流式生成人格补正，逐步更新
            accumulated = ""
            try:
                async for chunk in self._candidate_gen.generate_persona_correction_stream(
                    text, self._session_id,
                    on_progress=self._on_candidate_progress,
                ):
                    accumulated += chunk
                    self._signal_relay.candidate_updated.emit(accumulated)
            except Exception as e:
                logger.error("流式人格补正生成失败: %s", e)

            self._last_correction = accumulated.strip()

        return None

    # ========== CLI 终端 ==========

    def _on_pet_double_clicked(self):
        """双击桌宠：打开/关闭 CLI 终端。"""
        if self._cli_terminal.isVisible():
            self._cli_terminal.hide()
            self._set_pet_state_safe("idle")
        else:
            # 首次打开时显示 OpenHuman 连接状态
            if not getattr(self, "_cli_status_shown", False):
                if self._openhuman is not None:
                    try:
                        version = self._async_loop.run_coroutine(
                            self._openhuman.get_version()
                        ).result(timeout=5)
                        self._cli_terminal.append_message(
                            "system",
                            f"已接入 OpenHuman Agent (v{version})，可直接对话与执行操作。",
                        )
                    except Exception:
                        self._cli_terminal.append_message(
                            "system",
                            "已接入 OpenHuman Agent，可直接对话与执行操作。",
                        )
                else:
                    self._cli_terminal.append_message(
                        "system",
                        "OpenHuman 未连接，使用纯 LLM 对话模式。"
                        "（启动 openhuman-core 后重启可接入 Agent）",
                    )
                self._cli_status_shown = True
            self._cli_terminal.show()
            self._cli_terminal.raise_()
            self._cli_terminal.activateWindow()

    def _on_cli_message_sent(self, text: str):
        """CLI 终端发送消息。"""
        self._set_pet_state_safe("thinking")

        future = self._async_loop.run_coroutine(self._process_cli_message(text))
        future.add_done_callback(self._on_cli_reply_done)

    async def _process_cli_message(self, text: str):
        """处理 CLI 消息。

        CLI 终端直接对接 OpenHuman Agent，不回退到 LLM。
        不限制超时时间（OpenHuman 子 Agent 委托可能需要较长时间）。
        """
        # /new 命令：重置 CLI 线程，清除会话历史
        if text.strip().lower() in ("/new", "/reset", "新对话"):
            import time as _time
            self._cli_thread_id = f"cli_{self._session_id}_{int(_time.time())}"
            logger.info("CLI 线程已重置: %s", self._cli_thread_id)
            return "已开始新对话（会话历史已清除）。"

        # OpenHuman 不可用时给出明确提示（不回退到 LLM）
        if self._openhuman is None:
            logger.warning("OpenHuman 不可用，CLI 无法处理消息")
            return (
                "OpenHuman Agent 未连接，CLI 无法处理消息。"
                "请启动 openhuman-core 后重试。"
            )

        # EvoMap 凭据预检查（避免 orchestrator 委托给 tools_agent 卡死）
        message_to_send = self._maybe_add_evomap_credential_check(text)
        start_time = time.monotonic()
        route = "openhuman"
        fallback_reason = ""

        try:
            logger.info("路由到 OpenHuman Agent（直接响应，无超时限制）")
            reply = await self._openhuman.send_message(
                thread_id=self._cli_thread_id,
                content=message_to_send,
                agent_id=self._config.openhuman_agent_id or None,
                timeout=3600.0,  # 1 小时，实际不限制
            )
        except Exception as e:
            logger.warning("OpenHuman Agent 调用失败: %s", e)
            fallback_reason = f"error:{type(e).__name__}"
            reply = f"OpenHuman 处理失败: {e}"

        elapsed = time.monotonic() - start_time

        # 路由日志：记录每次路由选择，供 Evolver 进化路由策略
        await self._log_route(text, route, elapsed, fallback_reason)

        # 记录用户行为信号
        try:
            from evomap.pipeline.signal_logger import (
                log_route_decision,
                log_openhuman_reply,
            )
            log_route_decision(
                message=text,
                route=route,
                elapsed=elapsed,
                fallback_reason=fallback_reason,
                session_id=self._session_id,
            )
            log_openhuman_reply(
                message=text,
                reply=reply,
                elapsed=elapsed,
                success=not bool(fallback_reason),
                error_type=fallback_reason,
                session_id=self._session_id,
            )
        except Exception:
            pass

        # 记忆存储
        if self._memory is not None:
            try:
                from evomap.pipeline.memory import persist_conversation
                await persist_conversation(
                    self._memory,
                    self._session_id,
                    text,
                    reply,
                    auto_archive_threshold=self._config.auto_archive_threshold,
                )
            except Exception as e:
                logger.debug("记忆存储失败: %s", e)

        return reply

    def _should_use_openhuman(self, text: str) -> bool:
        """智能路由：判断消息是否需要 OpenHuman 工具调用。

        只有需要工具的问题才用 OpenHuman（避免 60s+ 延时）：
        - 包含 URL（需要访问网页）
        - 明确要求执行命令/脚本
        - 涉及 EvoMap 注册/操作（需要调用 API）
        - 明确要求读取/写入文件

        简单问题（问候、闲聊、知识问答、翻译、写作）直接用 LLM。

        进化机制：读取 route_keywords.json 中的 llm_keywords（进化产生的
        误判关键词），如果消息匹配则强制走 LLM，避免重复误判。
        """
        text_lower = text.lower().strip()

        # 0. 进化层：检查 route_keywords.json 中的 llm_keywords
        #    （由 RouteEvolver 分析路由日志后生成，强制走 LLM 避免重复误判）
        try:
            from pathlib import Path
            import json
            kw_path = Path("data/memory/route_keywords.json")
            if kw_path.exists():
                with open(kw_path, "r", encoding="utf-8") as f:
                    kw_config = json.load(f)
                llm_keywords = kw_config.get("llm_keywords", [])
                if any(kw.lower() in text_lower for kw in llm_keywords):
                    logger.debug("路由进化：匹配 LLM 关键词，强制走 LLM")
                    return False
        except Exception:
            pass  # 进化配置读取失败，使用默认逻辑

        # 1. 包含 URL → 需要 OpenHuman 访问网页
        if "http://" in text_lower or "https://" in text_lower:
            return True

        # 2. 明确要求执行命令/脚本
        cmd_keywords = [
            "执行", "运行", "命令", "终端", "shell", "cmd",
            "execute", "run command", "terminal",
        ]
        if any(kw in text_lower for kw in cmd_keywords):
            return True

        # 3. 涉及 EvoMap 注册/操作
        # 注意：a2a/node/marketplace 是通用术语，单独出现不触发（避免知识问答误判）
        # 只在包含操作动词时才触发
        evomap_op_keywords = [
            "evomap", "注册节点", "register node", "claim", "认领",
            "注册节点", "节点注册", "node register", "node claim",
        ]
        if any(kw in text_lower for kw in evomap_op_keywords):
            return True

        # 4. 明确要求读取/写入文件
        file_keywords = [
            "读取文件", "写入文件", "read file", "write file",
            "打开文件", "open file", "保存文件", "save file",
        ]
        if any(kw in text_lower for kw in file_keywords):
            return True

        # 5. 明确要求调用 API
        api_keywords = ["调用 api", "call api", "发送请求", "send request", "http request"]
        if any(kw in text_lower for kw in api_keywords):
            return True

        # 其他情况：简单问题，直接用 LLM
        return False

    async def _log_route(
        self, text: str, route: str, elapsed: float, fallback_reason: str = ""
    ) -> None:
        """记录路由选择到 route_log.jsonl，供 Evolver 进化路由策略。

        每条记录包含：时间戳、会话 ID、消息预览、路由选择（llm/openhuman）、
        延时、回退原因（如果有）。Evolver 通过 MEMORY_DIR 读取此文件，
        分析误判模式并进化路由关键词。
        """
        import json
        from pathlib import Path

        try:
            log_dir = Path("data/memory")
            log_dir.mkdir(parents=True, exist_ok=True)
            log_path = log_dir / "route_log.jsonl"

            entry = {
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "session_id": self._session_id,
                "message_preview": text[:100],
                "route": route,
                "elapsed": round(elapsed, 2),
                "fallback_reason": fallback_reason,
            }
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception as e:
            logger.debug("路由日志写入失败: %s", e)

    async def _route_evolve_loop(self):
        """后台定期运行路由进化 + 信号桥接（每 5 分钟）。

        1. 分析 route_log.jsonl 中的路由记录，找出误判模式，
           调整路由关键词，保存到 route_keywords.json。
        2. 将 user_signals.jsonl 桥接到 Evolver memory_graph.jsonl，
           让 Evolver 能读取用户行为信号进行进化。
        """
        while True:
            try:
                await asyncio.sleep(300)  # 5 分钟
                if self._route_evolver is not None:
                    evolved = self._route_evolver.evolve()
                    stats = evolved.get("stats", {})
                    if stats.get("misroutes", 0) > 0:
                        logger.info(
                            "路由进化: %d 误判, 移除 %d 关键词",
                            stats.get("misroutes", 0),
                            stats.get("keywords_removed", 0),
                        )

                # 信号桥接：将用户行为信号同步到 Evolver memory_graph.jsonl
                try:
                    from evomap.pipeline.signal_bridge import SignalBridge
                    bridge = SignalBridge()
                    sync_stats = bridge.sync()
                    if sync_stats.get("synced", 0) > 0:
                        logger.info(
                            "信号桥接: %d 条信号已同步到 Evolver",
                            sync_stats["synced"],
                        )
                except Exception as e:
                    logger.debug("信号桥接失败: %s", e)

                # 共享层同步：inputmethod ↔ OpenHuman 双向同步
                if self._openhuman is not None:
                    try:
                        from evomap.pipeline.shared_bridge import SharedBridge
                        shared = SharedBridge(self._openhuman)
                        # inputmethod → OpenHuman（用户偏好、进化产物）
                        to_stats = await shared.sync_to_openhuman()
                        # OpenHuman → inputmethod（记忆查询）
                        from_stats = await shared.sync_from_openhuman()
                        if to_stats.get("synced", 0) > 0 or from_stats.get("synced", 0) > 0:
                            logger.info(
                                "共享层同步: →OH %d 项, OH→ %d 项",
                                to_stats.get("synced", 0),
                                from_stats.get("synced", 0),
                            )
                    except Exception as e:
                        logger.debug("共享层同步失败: %s", e)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.debug("路由进化循环异常: %s", e)

    def _maybe_add_evomap_credential_check(self, text: str) -> str:
        """当消息涉及 EvoMap 注册时，附加客户端凭据预检查结果。

        orchestrator 的默认行为是委托给 tools_agent 检查凭据，但 tools_agent
        在 Windows headless 模式下会因 %USERPROFILE% 路径问题和 cmd /c 审批
        超时而卡死。此方法在客户端预先检查凭据，将结果附加到消息中，让
        orchestrator 不需要委托给子 Agent。

        只在消息包含 "evomap" 且包含 "skill.md"/"register"/"join" 时触发。
        """
        text_lower = text.lower()
        if "evomap" not in text_lower:
            return text
        if not any(kw in text_lower for kw in ("skill.md", "register", "join")):
            return text

        from pathlib import Path

        home = Path.home()
        evomap_dir = home / ".evomap"
        node_id_file = evomap_dir / "node_id"
        node_secret_file = evomap_dir / "node_secret"

        parts = []
        parts.append(f"凭据目录: {'存在' if evomap_dir.exists() else '不存在'}")
        if node_id_file.exists():
            try:
                node_id = node_id_file.read_text(encoding="utf-8").strip()
                parts.append(f"node_id: 存在 ({node_id[:10]}...)")
            except Exception:
                parts.append("node_id: 存在但读取失败")
        else:
            parts.append("node_id: 不存在")
        parts.append(f"node_secret: {'存在' if node_secret_file.exists() else '不存在'}")

        has_cred = node_id_file.exists() and node_secret_file.exists()
        if has_cred:
            parts.append("结论: 已有凭据，无需注册新节点")
        else:
            parts.append("结论: 无凭据，需要注册新节点")

        cred_status = "; ".join(parts)
        return (
            f"{text}\n\n"
            f"[客户端预检查结果] {cred_status}\n"
            f"请基于以上信息和 URL 内容，简要总结并告诉我下一步该怎么做。"
            f"不需要检查凭据（已检查）。"
        )

    async def _llm_fallback(self, enriched_message: str) -> str:
        """纯 LLM 推理回退（OpenHuman 不可用时使用）。"""
        from evomap.pipeline.agent import run_agent_inference_safe

        if self._llm is not None:
            return await run_agent_inference_safe(
                llm=self._llm,
                thread_id=self._session_id,
                enriched_message=enriched_message,
                timeout=self._config.llm_timeout,
                fallback_reply="抱歉，LLM 暂时无法响应，请检查 API 配置。",
            )
        return "LLM 服务不可用，请检查 config/.env 中的 LLM_API_KEY 配置。"

    def _on_cli_reply_done(self, future):
        """CLI Agent 回复完成（在异步线程中调用，通过信号中继更新 UI）。"""
        try:
            reply = future.result()
        except Exception as e:
            logger.error("CLI 消息处理失败: %s", e)
            reply = f"处理失败: {e}"

        # 通过信号中继在 UI 线程中显示回复
        self._signal_relay.cli_reply_ready.emit(reply)

    def _show_cli_reply(self, reply: str):
        """在 CLI 终端显示回复。"""
        self._cli_terminal.append_message("assistant", reply)
        self._set_pet_state_safe("idle")

    def _on_cli_fill_clicked(self):
        """CLI 填入按钮：将最后一条回复注入焦点窗口。"""
        reply = self._cli_terminal.get_last_reply()
        if reply and self._text_injector is not None:
            try:
                self._text_injector.inject(reply)
                logger.info("CLI 回复已填入焦点窗口")
            except Exception as e:
                logger.error("填入失败: %s", e)
        elif not reply:
            logger.warning("没有可填入的回复")

    # ========== 桌宠状态 ==========

    def _set_pet_state_safe(self, state: str):
        """线程安全地设置桌宠状态（通过信号中继）。"""
        if self._signal_relay is not None:
            self._signal_relay.pet_state_changed.emit(state)
        elif self._pet_window is not None:
            # 信号中继未初始化时（如启动阶段），直接设置
            from PyQt6.QtCore import QTimer
            QTimer.singleShot(0, lambda: self._pet_window.set_state(state))

    def _on_pet_state_changed(self, state: str):
        """在 UI 线程中设置桌宠状态。"""
        if self._pet_window is not None:
            self._pet_window.set_state(state)

    # ========== 退出 ==========

    def _quit(self):
        """退出应用。"""
        if self._qt_app:
            self._qt_app.quit()

    def _shutdown(self):
        """优雅关闭所有子模块。"""
        logger.info("正在关闭 AI 输入法...")

        # 注销快捷键
        if self._hotkey_mgr is not None:
            self._hotkey_mgr.unregister_all()

        # 隐藏 UI
        if self._pet_window:
            self._pet_window.hide()
        if self._candidate_bar:
            self._candidate_bar.hide()
        if self._cli_terminal:
            self._cli_terminal.hide()
        if self._tray_icon:
            self._tray_icon.hide()

        # 关闭异步模块
        if self._llm is not None:
            future = self._async_loop.run_coroutine(self._llm.close())
            try:
                future.result(timeout=3.0)
            except Exception:
                pass

        if self._memory is not None:
            future = self._async_loop.run_coroutine(self._memory.close())
            try:
                future.result(timeout=3.0)
            except Exception:
                pass

        # 停止 Evolver 自进化
        if self._evolution_mgr is not None:
            future = self._async_loop.run_coroutine(self._evolution_mgr.stop())
            try:
                future.result(timeout=5.0)
            except Exception:
                pass

        # 取消路由进化后台任务
        if self._route_evolve_task is not None:
            self._route_evolve_task.cancel()
            try:
                self._route_evolve_task = None
            except Exception:
                pass

        # 关闭 OpenHuman 适配器
        if self._openhuman is not None:
            future = self._async_loop.run_coroutine(self._openhuman.close())
            try:
                future.result(timeout=3.0)
            except Exception:
                pass

        # 停止异步事件循环
        self._async_loop.stop()

        # 释放单实例锁
        _release_singleton_lock(self._singleton_lock_fd)
        self._singleton_lock_fd = None

        logger.info("AI 输入法已关闭")


def main():
    """主入口函数。"""
    app = InputMethodApp()
    app.run()


if __name__ == "__main__":
    main()
