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
        # 注意：os.ftruncate 在 Python 3.12 Windows 上不存在（3.13 才加入），
        # 用 hasattr 守卫避免 AttributeError 逃逸到外层 except 导致锁获取失败。
        try:
            pid_bytes = f"{os.getpid()}\n".encode()
            os.write(fd, pid_bytes)
            if hasattr(os, "ftruncate"):
                os.ftruncate(fd, len(pid_bytes))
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
            task_completed = pyqtSignal(int, str)  # TaskOverlay item_id, 结果文本
            openhuman_started = pyqtSignal(object)  # OpenHuman 被唤起，携带 _StreamingContext
            openhuman_progress = pyqtSignal(str, str)  # 来源标签, 进度文本（流式记录到 CLI）
            cli_status_ready = pyqtSignal(str)  # CLI 初始状态文本（异步获取后追加）

        self._relay = _Relay()
        self.cli_reply_ready = self._relay.cli_reply_ready
        self.candidates_ready = self._relay.candidates_ready
        self.candidate_added = self._relay.candidate_added
        self.candidate_updated = self._relay.candidate_updated
        self.clear_extra_candidates = self._relay.clear_extra_candidates
        self.op_result_ready = self._relay.op_result_ready
        self.pet_state_changed = self._relay.pet_state_changed
        self.task_completed = self._relay.task_completed
        self.openhuman_started = self._relay.openhuman_started
        self.openhuman_progress = self._relay.openhuman_progress
        self.cli_status_ready = self._relay.cli_status_ready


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
        """停止事件循环线程，并清理协程与执行器。"""
        if self._loop and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._loop.stop)
        if self._thread:
            self._thread.join(timeout=3.0)
            if self._thread.is_alive():
                logger.warning(
                    "AsyncLoopThread 3 秒内未退出，可能存在未决协程泄漏"
                )
        # 关闭事件循环前清理异步生成器与默认执行器
        if self._loop and not self._loop.is_closed():
            try:
                self._loop.run_until_complete(self._loop.shutdown_asyncgens())
            except Exception as e:
                logger.warning("shutdown_asyncgens 失败: %s", e)
            try:
                self._loop.run_until_complete(
                    self._loop.shutdown_default_executor()
                )
            except Exception as e:
                logger.warning("shutdown_default_executor 失败: %s", e)
            self._loop.close()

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

    async def _rpc_call(self, *args, **kwargs):
        """静默失败的 RPC 占位，避免 EvolutionConsumer 调用时抛 AttributeError。"""
        return None

    async def close(self):
        pass


class _StreamingContext:
    """单次流式生成的隔离上下文。

    每次语音输入/意见反馈/快速输入都创建独立的 context，
    隔离 original_text / correction / task_id，避免多个并发流式
    互相覆盖（例如 OpenHuman 后台处理时用户发起新语音输入）。
    """

    __slots__ = ("original_text", "correction", "task_id", "feedback")

    def __init__(self) -> None:
        self.original_text: str = ""
        self.correction: str = ""
        self.task_id: int | None = None  # TaskOverlay 处理项 ID（OpenHuman 唤起时设置）
        self.feedback: str | None = None  # 意见反馈模式下的意见文本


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
        # 实时转写：录音过程中的部分识别定时器和 task_overlay 任务 ID
        self._stt_streaming_timer = None
        self._stt_streaming_task_id: int | None = None
        self._llm = None  # LLMAdapter
        self._memory = None  # FileMemory
        self._candidate_gen = None
        self._agent_ops = None
        self._text_injector = None
        self._hotkey_mgr = None
        self._openhuman = None       # OpenHuman 智能体适配器
        self._evolution_mgr = None   # Evolver 自进化管理器
        self._evolution_consumer = None  # 进化产物消费者（供人格切换）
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
        # 当前流式生成的隔离上下文（每次流式开始时创建）。
        # _on_candidate_progress 检测到 __openhuman_start__ 时，
        # 通过 openhuman_started 信号携带此对象到 UI 线程。
        self._current_streaming_ctx: _StreamingContext | None = None
        # OpenHuman 思考增量缓冲区：累积 thinking_delta 片段，避免只显示最后几个字符
        self._oh_thinking_buffer: str = ""
        # 当前思考缓冲区对应的子 Agent 前缀，前缀变化时重置缓冲区
        self._oh_thinking_key: str = ""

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

    async def _rebuild_stt_engine(self) -> None:
        """（重新）创建 STT 引擎并后台预加载模型。

        在 _init_async_modules 与 /dialect 命令切换方言后调用，
        避免 _stt_engine 长时间为 None 导致录音被拒。
        """
        try:
            from inputmethod.stt.engine import create_stt_engine
            self._stt_engine = create_stt_engine(self._config)
            engine_type = type(self._stt_engine).__name__
            logger.info(
                "STT 引擎已初始化（%s, model=%s, dialect=%s）",
                engine_type,
                self._config.stt_model,
                self._config.stt_dialect,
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

    async def _init_async_modules(self):
        """初始化所有异步子模块（在异步线程中执行）。"""
        await self._rebuild_stt_engine()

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
                self._evolution_consumer = consumer  # 保存引用，供人格切换使用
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
        self._signal_relay.task_completed.connect(self._on_task_completed)
        self._signal_relay.openhuman_started.connect(self._on_openhuman_started)
        self._signal_relay.openhuman_progress.connect(self._on_openhuman_progress)
        self._signal_relay.cli_status_ready.connect(self._on_cli_status_ready)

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
        self._pet_window = PetWindow(
            pet_size=self._config.pet_size,
            persona_id=self._config.current_persona_id,
        )
        self._pet_window.double_clicked.connect(self._on_pet_double_clicked)
        self._pet_window.persona_changed.connect(self._on_persona_changed)

        # 候选栏
        self._candidate_bar = CandidateBar()
        self._candidate_bar.selected.connect(self._on_candidate_selected)
        self._candidate_bar.cancelled.connect(self._on_candidate_cancelled)
        self._candidate_bar.resubmitted.connect(self._on_candidate_resubmitted)
        self._candidate_bar.dispatched.connect(self._on_candidate_dispatched)

        # 桌宠头顶处理项叠加层（操作项点击 → 后显示转圈，完成变 ✓）
        from inputmethod.ui.task_overlay import TaskOverlay
        self._task_overlay = TaskOverlay()
        self._task_overlay.result_clicked.connect(self._on_task_result_clicked)
        self._pet_window.moved.connect(self._on_pet_moved)

        # CLI 终端
        self._cli_terminal = CLITerminal()
        self._cli_terminal.message_sent.connect(self._on_cli_message_sent)
        self._cli_terminal.fill_clicked.connect(self._on_cli_fill_clicked)

        # 历史记录面板（懒加载）
        self._history_panel = None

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
            # 启动实时转写（如果配置启用且引擎支持）
            self._start_streaming_recognition()
        except Exception as e:
            logger.error("录音启动失败: %s", e)
            self._recording = False
            self._set_pet_state_safe("idle")

    def _start_streaming_recognition(self):
        """启动实时转写定时器（如果配置启用且 STT 引擎支持流式）。

        在录音过程中定时调用 recognize_partial，将部分识别结果
        显示在桌宠头顶的 task_overlay 上。
        """
        if not self._config.stt_streaming_enabled:
            return
        if self._stt_engine is None or not self._stt_engine.supports_streaming():
            return
        try:
            from PyQt6.QtCore import QTimer
            interval_ms = int(self._config.stt_streaming_interval * 1000)
            self._stt_streaming_timer = QTimer(self)
            self._stt_streaming_timer.timeout.connect(self._on_streaming_tick)
            self._stt_streaming_timer.start(interval_ms)
            # 添加 task_overlay 任务显示部分识别
            self._stt_streaming_task_id = self._task_overlay.add_task("正在听…")
            logger.info("实时转写已启用 (间隔 %.1fs)", self._config.stt_streaming_interval)
        except Exception as e:
            logger.warning("启动实时转写失败: %s", e)

    def _on_streaming_tick(self):
        """实时转写定时器回调：调用 recognize_partial 并更新 task_overlay。"""
        if self._stt_engine is None or not self._recording:
            return
        try:
            # 获取当前录音 buffer 快照
            audio_buffer = self._stt_engine.get_recording_snapshot()
            if len(audio_buffer) == 0:
                return
            # 在异步线程中做部分识别（避免阻塞 UI）
            future = self._async_loop.run_coroutine(
                self._do_partial_recognize(audio_buffer)
            )
            future.add_done_callback(self._on_partial_recognize_done)
        except Exception as e:
            logger.debug("实时转写 tick 异常: %s", e)

    async def _do_partial_recognize(self, audio_buffer) -> str:
        """在异步线程中执行部分识别（避免阻塞 Qt 事件循环）。"""
        try:
            return self._stt_engine.recognize_partial(audio_buffer)
        except Exception as e:
            logger.debug("部分识别异常: %s", e)
            return ""

    def _on_partial_recognize_done(self, future):
        """部分识别完成回调：更新 task_overlay 显示。"""
        try:
            text = future.result()
        except Exception:
            return
        if not text:
            return
        # 更新 task_overlay：移除旧任务，添加新任务
        if self._stt_streaming_task_id is not None:
            self._task_overlay.remove_task(self._stt_streaming_task_id)
        display_text = f"正在听: {text[:60]}" if len(text) > 60 else f"正在听: {text}"
        self._stt_streaming_task_id = self._task_overlay.add_task(display_text)

    def _stop_streaming_recognition(self):
        """停止实时转写定时器并清理 task_overlay。"""
        if self._stt_streaming_timer is not None:
            self._stt_streaming_timer.stop()
            self._stt_streaming_timer = None
        if self._stt_streaming_task_id is not None:
            self._task_overlay.remove_task(self._stt_streaming_task_id)
            self._stt_streaming_task_id = None

    def _on_voice_hotkey_up(self):
        """语音快捷键松开：停止录音并识别。"""
        if not self._recording:
            return
        self._recording = False
        self._set_pet_state_safe("thinking")
        logger.info("停止录音，开始识别...")

        # 停止实时转写定时器
        self._stop_streaming_recognition()

        try:
            self._stt_engine.stop_recording()
        except Exception as e:
            logger.error("停止录音失败: %s", e)
            self._set_pet_state_safe("idle")
            return

        # 根据模式选择处理流程
        ctx = _StreamingContext()
        if self._voice_mode == "feedback":
            future = self._async_loop.run_coroutine(self._process_feedback_streaming(ctx))
        else:
            future = self._async_loop.run_coroutine(self._process_voice_input_streaming(ctx))
        future.add_done_callback(lambda f, c=ctx: self._on_voice_process_done(f, c))

    async def _process_voice_input_streaming(self, ctx: _StreamingContext):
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

        # 设置当前流式上下文（供 _on_candidate_progress 的 __openhuman_start__ 携带）
        ctx.original_text = text
        self._current_streaming_ctx = ctx

        # 2. 立即显示原话候选（候选栏弹出）
        self._signal_relay.candidates_ready.emit(
            [Candidate(text=text, label="原话")]
        )
        # 保存原话用于意见反馈（全局，供下次意见反馈读取）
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
                    ctx.correction = accumulated
                    self._signal_relay.candidate_updated.emit(accumulated)
            except Exception as e:
                logger.error("流式人格补正生成失败: %s", e)

            # 保存补正结果
            correction = accumulated.strip()
            ctx.correction = correction
            self._last_correction = correction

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

    async def _process_feedback_streaming(self, ctx: _StreamingContext):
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

        # 设置当前流式上下文
        ctx.original_text = self._last_original_text
        ctx.feedback = feedback
        self._current_streaming_ctx = ctx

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
                    ctx.correction = accumulated
                    self._signal_relay.candidate_updated.emit(accumulated)
            except Exception as e:
                logger.error("流式人格补正生成失败: %s", e)

            # 更新补正结果
            correction = accumulated.strip()
            ctx.correction = correction
            self._last_correction = correction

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
            except Exception as e:
                logger.warning("记录意见反馈信号失败: %s", e)

            # 将意见反馈同步到 SharedBridge（供 OpenHuman 读取）
            try:
                from evomap.pipeline.shared_bridge import SharedBridge
                bridge = SharedBridge()
                bridge.add_user_preference(
                    f"意见反馈: {feedback[:100]}（原话: {self._last_original_text[:50]}）"
                )
            except Exception as e:
                logger.warning("同步意见反馈到 SharedBridge 失败: %s", e)

        return None

    def _on_voice_process_done(self, future, ctx: _StreamingContext):
        """语音处理完成的回调（在异步线程中调用，恢复桌宠状态）。

        使用 ctx 隔离的 task_id/correction，避免多流式并发时覆盖。
        """
        try:
            future.result()
        except Exception as e:
            logger.error("语音处理异常: %s", e)

        # 如果该流式唤起了 OpenHuman（ctx.task_id 不为 None），标记处理项完成
        # 结果为人格补正文本（合并了 OpenHuman 结果）
        if ctx.task_id is not None:
            result = ctx.correction or "(无结果)"
            logger.info(
                "[OVERLAY] 流式完成，标记 task_completed item_id=%d result=%s",
                ctx.task_id, result[:50],
            )
            self._signal_relay.task_completed.emit(ctx.task_id, result)
            # 在 CLI 记录最终结果
            self._signal_relay.openhuman_progress.emit(
                "openhuman_done", f"[OpenHuman] 完成：{result}"
            )
        else:
            # 该流式未唤起 OpenHuman。
            # 仅当没有其他后台 OpenHuman 任务时才恢复 idle，
            # 否则保持 thinking（其他任务还在跑）。
            has_other_pending = self._task_overlay.has_pending()
            if has_other_pending:
                logger.info("[OVERLAY] 流式完成，无 task 但有其他后台任务，保持 thinking")
            else:
                logger.info("[OVERLAY] 流式完成，无 task 无后台任务，恢复 idle")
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

        特殊文本 "__openhuman_start__" 表示 OpenHuman 被唤起，触发按钮切换
        和桌宠头顶处理项添加。信号携带当前流式上下文，避免多流式并发时覆盖。

        所有 OpenHuman 进度同时流式记录到 CLI 终端，方便用户双击桌宠查看。
        """
        if text == "__openhuman_start__":
            ctx = self._current_streaming_ctx
            logger.info("[OVERLAY] 收到 __openhuman_start__ 信号，发出 openhuman_started ctx=%s", id(ctx))
            self._signal_relay.openhuman_started.emit(ctx)
            return
        self._signal_relay.candidate_updated.emit(text)
        # OpenHuman 进度同时转发到 CLI（流式记录）
        self._signal_relay.openhuman_progress.emit("候选栏", text)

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
        ctx = _StreamingContext()
        future = self._async_loop.run_coroutine(
            self._process_resubmitted_feedback(ctx, text)
        )
        future.add_done_callback(lambda f, c=ctx: self._on_voice_process_done(f, c))

    async def _process_resubmitted_feedback(self, ctx: _StreamingContext, feedback: str):
        """处理编辑后重新提交的意见（跳过 STT，直接生成补正）。

        流程类似 _process_feedback_streaming，但不需要 STT 识别：
            1. 清除除原话外的所有候选
            2. 添加"意见"行显示编辑后的文本
            3. 添加占位"人格补正"候选
            4. 流式生成补正
        """
        from inputmethod.agent.candidates import Candidate

        # 设置当前流式上下文
        ctx.original_text = self._last_original_text
        ctx.feedback = feedback
        self._current_streaming_ctx = ctx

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
                    ctx.correction = accumulated
                    self._signal_relay.candidate_updated.emit(accumulated)
            except Exception as e:
                logger.error("流式人格补正生成失败: %s", e)

            # 更新补正结果
            correction = accumulated.strip()
            ctx.correction = correction
            self._last_correction = correction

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

    # ========== 桌宠头顶处理项叠加层（TaskOverlay） ==========

    def _on_openhuman_started(self, ctx: _StreamingContext):
        """OpenHuman 被唤起（UI 线程）：切换人格补正行 ✓→→，添加桌宠头顶处理项。

        当 _try_agent_action 检测到需要 OpenHuman 时，通过 on_progress 回调
        发出 "__openhuman_start__" 信号，携带当前流式上下文 ctx。用户此时可以：
        - 等待 OpenHuman 完成，结果合并到人格补正（原有行为）
        - 点击 → 关闭候选框，通过桌宠头顶处理项跟踪进度

        task_id 写入 ctx，流式完成时 _on_voice_process_done 用 ctx.task_id 标记完成。
        """
        logger.info("[OVERLAY] _on_openhuman_started 触发 ctx=%s，切换按钮 + 添加处理项", id(ctx))
        # 切换人格补正行按钮 ✓ → →
        self._candidate_bar.set_last_item_dispatch_mode(True)
        logger.info("[OVERLAY] set_last_item_dispatch_mode(True) 已调用")

        # 在桌宠头顶添加处理项（转圈状态）
        summary = (ctx.original_text or ctx.feedback or "OpenHuman 处理中")
        if len(summary) > 14:
            summary = summary[:14] + "…"
        item_id = self._task_overlay.add_task(summary)
        self._update_task_overlay_position()
        # task_id 写入 ctx，_on_voice_process_done 用它标记完成
        ctx.task_id = item_id
        logger.info("[OVERLAY] 处理项已添加 item_id=%d summary=%s ctx=%s", item_id, summary[:30], id(ctx))

        # 在 CLI 记录 OpenHuman 唤起（用户可双击桌宠查看）
        if self._cli_terminal is not None:
            feedback_text = ctx.feedback or ctx.original_text or ""
            if feedback_text:
                self._cli_terminal.append_message(
                    "user", f"[候选栏→OpenHuman] {feedback_text}"
                )
            self._cli_terminal.update_last_progress(
                "openhuman_progress", "[OpenHuman] 已唤起，正在处理…"
            )

    def _on_candidate_dispatched(self, text: str, label: str):
        """操作项/人格补正行点击 → 按钮：关闭候选框，派发到后台处理。

        两种场景：
        1. OpenHuman 已唤起（当前流式 ctx 有 task_id）：人格补正行的 → 被点击，
           候选框关闭，OpenHuman 继续在后台运行，处理项已在桌宠头顶显示。
        2. 真正的操作项（is_op=True，当前 ctx 无 task_id）：执行 _execute_op，
           在桌宠头顶添加新的处理项。
        """
        logger.info("候选项派发到后台: label=%s text=%s", label, text[:50])

        ctx = self._current_streaming_ctx
        if ctx is not None and ctx.task_id is not None:
            # 场景 1：OpenHuman 已在后台运行，候选框已自动关闭，无需额外操作
            # 桌宠保持 thinking 状态，处理项继续转圈
            self._set_pet_state_safe("thinking")
            return

        # 场景 2：真正的操作项，异步执行 _execute_op
        summary = text[:14] + "…" if len(text) > 14 else text
        item_id = self._task_overlay.add_task(summary)
        self._update_task_overlay_position()

        future = self._async_loop.run_coroutine(self._execute_op(text))
        future.add_done_callback(
            lambda f, iid=item_id: self._on_op_done_with_overlay(f, iid)
        )
        self._set_pet_state_safe("thinking")

    def _on_op_done_with_overlay(self, future, item_id: int):
        """操作执行完成（overlay 模式）：通过信号中继在 UI 线程更新 TaskOverlay。"""
        try:
            result = future.result()
        except Exception as e:
            logger.error("操作执行失败: %s", e)
            result = ""
        self._signal_relay.task_completed.emit(item_id, result or "(无结果)")

    def _on_task_completed(self, item_id: int, result: str):
        """TaskOverlay 处理项完成回调（UI 线程）：转圈变 ✓。"""
        self._task_overlay.complete_task(item_id, result)
        # 没有处理中的项了，桌宠恢复 idle
        if not self._task_overlay.has_pending():
            self._set_pet_state_safe("idle")

    def _on_task_result_clicked(self, item_id: int, result: str):
        """点击桌宠头顶的 ✓ 项：移除处理项，恢复候选框显示结果。"""
        self._task_overlay.remove_task(item_id)

        # 在桌宠位置显示候选框，展示操作结果
        from inputmethod.agent.candidates import Candidate
        candidates = [Candidate(text=result, label="操作结果")]
        pet_x = self._pet_window.x()
        pet_y = self._pet_window.y()
        self._candidate_bar.show_at(pet_x, pet_y - 20, candidates)

    def _on_pet_moved(self):
        """桌宠移动时更新 TaskOverlay 位置。"""
        self._update_task_overlay_position()

    def _on_openhuman_progress(self, source: str, text: str):
        """OpenHuman 进度回调（UI 线程）：流式记录到 CLI 终端。

        候选栏和 CLI 的 OpenHuman 调用进度都通过此方法记录到 CLI，
        用户双击桌宠即可查看完整的 OpenHuman 交互过程。

        显示策略：
        - 工具调用/返回/审批等独立事件 → 追加新行（保留完整操作记录）
        - 思考增量 → 累积到缓冲区，更新最后一行（避免只显示最后几个字符）
        """
        if self._cli_terminal is None:
            return
        # "openhuman_done" 标记最终结果，单独显示一行
        if source == "openhuman_done":
            self._oh_thinking_buffer = ""  # 重置思考缓冲区
            self._oh_thinking_key = ""
            self._cli_terminal.append_message("assistant", text)
            return

        source_tag = source if source != "候选栏" else ""
        prefix = f"[OpenHuman·{source_tag}] " if source_tag else "[OpenHuman] "

        # 独立事件追加新行（保留完整操作记录）
        _APPEND_PREFIXES = ("调用工具:", "工具返回:", "工具完成:", "子Agent调用:", "等待审批:", "回复:")
        if any(text.startswith(p) for p in _APPEND_PREFIXES):
            self._oh_thinking_buffer = ""  # 重置思考缓冲区
            self._oh_thinking_key = ""
            self._cli_terminal.append_message("system", prefix + text)
        elif "思考: " in text:
            # 思考增量（主 Agent 或子 Agent）→ 累积到缓冲区
            # 子 Agent 格式: "[agent_id#iteration] 思考: {delta}"
            # 主 Agent 格式: "思考: {delta}"
            idx = text.index("思考: ")
            thinking_prefix = text[:idx]  # 子 Agent 前缀，如 "[tools_agent#9] "
            delta = text[idx + len("思考: "):]
            # 前缀变化（不同子 Agent 或不同迭代）时重置缓冲区
            if thinking_prefix != self._oh_thinking_key:
                self._oh_thinking_buffer = delta
                self._oh_thinking_key = thinking_prefix
            else:
                self._oh_thinking_buffer += delta
            # 截断显示，避免缓冲区过长
            display = self._oh_thinking_buffer[-500:] if len(self._oh_thinking_buffer) > 500 else self._oh_thinking_buffer
            self._cli_terminal.update_last_progress(
                "openhuman_progress", prefix + thinking_prefix + "思考: " + display
            )
        else:
            # 其他进度摘要 → 直接更新最后一行
            self._cli_terminal.update_last_progress("openhuman_progress", prefix + text)

    def _update_task_overlay_position(self):
        """更新 TaskOverlay 位置，跟随桌宠。"""
        self._task_overlay.anchor_to(
            self._pet_window.x(),
            self._pet_window.y(),
            self._pet_window._pet_size,
        )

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
        ctx = _StreamingContext()
        future = self._async_loop.run_coroutine(self._generate_from_text_streaming(ctx, text))
        future.add_done_callback(lambda f, c=ctx: self._on_voice_process_done(f, c))

    async def _generate_from_text_streaming(self, ctx: _StreamingContext, text: str):
        """从文本流式生成候选（跳过 STT）。

        与语音输入流式流程一致：先显示原话，再流式生成人格补正。
        """
        from inputmethod.agent.candidates import Candidate

        # 设置当前流式上下文
        ctx.original_text = text
        self._current_streaming_ctx = ctx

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
                    ctx.correction = accumulated
                    self._signal_relay.candidate_updated.emit(accumulated)
            except Exception as e:
                logger.error("流式人格补正生成失败: %s", e)

            correction = accumulated.strip()
            ctx.correction = correction
            self._last_correction = correction

        return None

    # ========== CLI 终端 ==========

    def _on_persona_changed(self, persona_id: str):
        """人格切换回调：更新候选生成器和进化消费者的当前人格。"""
        logger.info("切换人格: %s", persona_id)
        # 更新候选生成器
        if self._candidate_gen is not None:
            try:
                self._candidate_gen.switch_persona(persona_id)
            except Exception as e:
                logger.warning("候选生成器切换人格失败: %s", e)
        # 更新进化消费者
        if self._evolution_consumer is not None:
            try:
                self._evolution_consumer.set_persona(persona_id)
            except Exception as e:
                logger.warning("进化消费者切换人格失败: %s", e)
        # 在 CLI 终端显示切换提示
        if self._cli_terminal is not None and self._cli_terminal.isVisible():
            try:
                info = self._config.get_persona_info(persona_id)
                self._cli_terminal.append_message(
                    "system",
                    f"已切换到「{info.get('name', persona_id)}」人格。",
                )
            except Exception:
                pass

    def _on_pet_double_clicked(self):
        """双击桌宠：打开/关闭 CLI 终端。"""
        if self._cli_terminal.isVisible():
            self._cli_terminal.hide()
            self._set_pet_state_safe("idle")
        else:
            # 首次打开时显示 OpenHuman 连接状态
            if not getattr(self, "_cli_status_shown", False):
                if self._openhuman is not None:
                    # 先显示通用消息，再异步获取版本号（避免阻塞 UI 线程）
                    self._cli_terminal.append_message(
                        "system",
                        "已接入 OpenHuman Agent，可直接对话与执行操作。",
                    )
                    future = self._async_loop.run_coroutine(
                        self._openhuman.get_version()
                    )
                    future.add_done_callback(self._on_version_fetched)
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

    def _on_version_fetched(self, future):
        """异步获取 OpenHuman 版本号完成（运行在异步线程）。"""
        try:
            version = future.result()
            if version:
                self._signal_relay.cli_status_ready.emit(
                    f"OpenHuman Agent 版本: v{version}"
                )
        except Exception:
            pass  # 获取版本失败不影响使用

    def _on_cli_status_ready(self, text: str):
        """CLI 初始状态文本就绪（UI 线程）：追加到终端。"""
        if self._cli_terminal and self._cli_terminal.isVisible():
            self._cli_terminal.append_message("system", text)

    def _on_cli_message_sent(self, text: str):
        """CLI 终端发送消息。"""
        self._set_pet_state_safe("thinking")
        # 立即显示进度占位，后续 on_progress 会流式更新
        if self._cli_terminal is not None:
            self._cli_terminal.update_last_progress(
                "openhuman_progress", "[OpenHuman·CLI] 正在处理…"
            )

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

        # /privacy 命令：切换隐私模式（不写入 memory 和信号日志）
        stripped = text.strip().lower()
        if stripped in ("/privacy", "/privacy on", "/privacy 1", "隐私模式", "临时对话"):
            self._set_privacy_mode(True)
            return "已启用隐私模式（临时对话）：本次会话不写入 memory 和信号日志。"
        if stripped in ("/privacy off", "/privacy 0", "退出隐私", "关闭隐私"):
            self._set_privacy_mode(False)
            return "已关闭隐私模式：恢复正常记录。"
        if stripped in ("/privacy status", "/privacy?"):
            from evomap.pipeline.signal_logger import is_privacy_mode
            return f"隐私模式当前状态: {'启用（不记录）' if is_privacy_mode() else '关闭（正常记录）'}"

        # /help 命令：列出可用命令
        if stripped in ("/help", "/?", "帮助"):
            return (
                "可用命令：\n"
                "  /new, /reset, 新对话 — 开始新对话\n"
                "  /privacy [on|off|status] — 切换/查询隐私模式（临时对话不记录）\n"
                "  /persona [list|market|upload|install|<名称>] — 人格管理\n"
                "    /persona <名称>         切换人格（如 猫娘、商务助手）\n"
                "    /persona list           列出本地人格\n"
                "    /persona market <关键词> 搜索 Hub 人格市场\n"
                "    /persona upload <id>    上传人格到 Hub\n"
                "    /persona install <aid>  从 Hub 安装人格\n"
                "  /dialect <方言> — 切换 STT 方言（mandarin/cantonese/sichuan/shanghai/minnan/hakka）\n"
                "  /llm [list|switch <provider>] — LLM provider 管理（openai/deepseek/qwen/ollama/...）\n"
                "  /history — 打开历史记录面板（对话/信号/进化产物）\n"
                "  /export [json|markdown] [all|memory|signals|genes] — 导出数据\n"
                "  /help — 显示此帮助"
            )

        # /persona 命令：切换人格 + 人格市场子命令
        if stripped == "/persona" or stripped.startswith("/persona "):
            args = stripped[len("/persona"):].strip().split(maxsplit=1)
            sub = args[0] if args else ""
            sub_args = args[1] if len(args) > 1 else ""

            if sub in ("", "list"):
                # /persona 或 /persona list — 列出本地人格
                personas = self._config.list_personas()
                lines = [f"本地人格（{len(personas)} 个）:"]
                for pid, pname in personas:
                    mark = " *" if pid == self._config.current_persona_id else ""
                    lines.append(f"  - {pid}: {pname}{mark}")
                lines.append("")
                lines.append("子命令: /persona <名称> 切换 | /persona market <关键词> 搜索市场 | /persona upload <id> 上传 | /persona install <asset_id> 安装")
                return "\n".join(lines)

            if sub == "market":
                # /persona market [query] — 搜索 Hub 人格市场
                query = sub_args.strip()
                from inputmethod.agent.evomap_hub import search_persona_genes
                try:
                    personas = await search_persona_genes(query, timeout=15.0)
                except Exception as e:
                    return f"搜索人格市场失败: {e}"
                if not personas:
                    return f"未找到匹配的人格（query={query or '空'}）。可能未配置 EvoMap 凭证或网络不通。"
                lines = [f"Hub 人格市场（{len(personas)} 个，query={query or '热门'}）:"]
                for p in personas:
                    lines.append(
                        f"  - asset_id={p['asset_id']}"
                        f" name={p['name']}"
                        f" author={p['author'][:20]}"
                        f" conf={p.get('confidence', 0):.2f}"
                    )
                    if p.get("style_hint"):
                        lines.append(f"      style: {p['style_hint'][:80]}")
                lines.append("")
                lines.append("使用 /persona install <asset_id> 安装")
                return "\n".join(lines)

            if sub == "upload":
                # /persona upload <id> — 上传指定人格到 Hub
                persona_id = sub_args.strip()
                if not persona_id:
                    return "用法: /persona upload <人格 ID>（先用 /persona list 查看）"
                try:
                    info = self._config.get_persona_info(persona_id)
                except Exception:
                    return f"未找到人格: {persona_id}"
                from inputmethod.agent.evomap_hub import upload_persona_gene
                try:
                    result = await upload_persona_gene(
                        persona_id=persona_id,
                        name=info.get("name", persona_id),
                        style_hint=info.get("style_hint", ""),
                    )
                except Exception as e:
                    return f"上传失败: {e}"
                if result is None:
                    return f"上传失败：可能未配置 EvoMap 凭证（~/.evomap/node_id 和 node_secret）"
                return f"人格已上传: {info.get('name', persona_id)} → asset_id={result.get('asset_id')}"

            if sub == "install":
                # /persona install <asset_id> — 从 Hub 下载并安装
                asset_id = sub_args.strip()
                if not asset_id:
                    return "用法: /persona install <asset_id>（先用 /persona market 查找）"
                from inputmethod.agent.evomap_hub import install_persona_gene
                try:
                    local_id = await install_persona_gene(
                        asset_id=asset_id,
                        config=self._config,
                    )
                except Exception as e:
                    return f"安装失败: {e}"
                if local_id is None:
                    return f"安装失败：无法拉取或解析人格 Gene（asset_id={asset_id}）"
                info = self._config.get_persona_info(local_id)
                return f"已安装人格: {info.get('name', local_id)}（id={local_id}）。使用 /persona {info.get('name', local_id)} 切换。"

            # 默认：当作人格名称切换
            return self._switch_persona_by_name(sub if sub else sub_args)

        # /dialect 命令：切换方言（立即异步重建 STT 引擎）
        if stripped.startswith("/dialect "):
            dialect = stripped[len("/dialect "):].strip()
            valid = {"mandarin", "cantonese", "sichuan", "shanghai", "minnan", "hakka"}
            if dialect not in valid:
                return f"无效方言: {dialect}。支持: {', '.join(sorted(valid))}"
            if self._recording:
                return "正在录音，无法切换方言，请先停止录音"
            os.environ["STT_DIALECT"] = dialect
            # 释放旧引擎并异步重建，避免 _stt_engine 长时间为 None
            self._stt_engine = None
            self._async_loop.run_coroutine(self._rebuild_stt_engine())
            return f"已切换方言为: {dialect}（正在重建 STT 引擎，请稍候）"

        # /llm 命令：LLM provider 管理
        if stripped == "/llm" or stripped.startswith("/llm "):
            args = stripped[len("/llm"):].strip().split(maxsplit=1)
            sub = args[0] if args else ""
            sub_args = args[1] if len(args) > 1 else ""

            if sub in ("", "list"):
                providers = self._config.list_llm_providers()
                current = self._config.llm_provider
                lines = [f"LLM Provider（当前: {current}）:"]
                for pid, label in providers:
                    mark = " *" if pid == current else ""
                    lines.append(f"  - {pid}: {label}{mark}")
                lines.append("")
                lines.append(f"当前 base_url: {self._config.llm_base_url}")
                lines.append(f"当前 model:    {self._config.llm_model}")
                lines.append("")
                lines.append("切换: /llm switch <provider>  例如 /llm switch deepseek")
                return "\n".join(lines)

            if sub == "switch":
                provider = sub_args.strip().lower()
                if not provider:
                    return "用法: /llm switch <provider>（先用 /llm list 查看）"
                if not self._config.switch_llm_provider(provider):
                    return f"未知 provider: {provider}。使用 /llm list 查看"
                return (
                    f"已切换 LLM provider 为: {provider}\n"
                    f"  base_url: {self._config.llm_base_url}\n"
                    f"  model:    {self._config.llm_model}\n"
                    f"注意：需要重启输入法生效（新 provider 的 API Key 必须在 .env 中配置）"
                )

            return "用法: /llm [list|switch <provider>]"

        # /export 命令：导出数据
        if stripped.startswith("/export"):
            parts = stripped.split()
            fmt = "json"
            data_type = "all"
            if len(parts) >= 2:
                if parts[1] in ("json", "markdown", "md"):
                    fmt = "markdown" if parts[1] == "md" else parts[1]
                else:
                    data_type = parts[1]
            if len(parts) >= 3:
                if parts[2] in ("json", "markdown", "md"):
                    fmt = "markdown" if parts[2] == "md" else parts[2]
                else:
                    data_type = parts[2]
            return await self._export_data(fmt=fmt, data_type=data_type)

        # /history 命令：打开历史记录面板
        if stripped in ("/history", "/hist", "历史", "历史记录"):
            self._show_history_panel()
            return "已打开历史记录面板（对话/信号/进化产物三标签页）。"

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
            # CLI 自身的 OpenHuman 调用也流式显示进度
            def _cli_on_progress(progress_text: str) -> None:
                self._signal_relay.openhuman_progress.emit("CLI", progress_text)

            reply = await self._openhuman.send_message(
                thread_id=self._cli_thread_id,
                content=message_to_send,
                agent_id=self._config.openhuman_agent_id or None,
                timeout=86400.0,  # 24 小时（实质不限制）
                on_progress=_cli_on_progress,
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

    def _set_privacy_mode(self, enabled: bool) -> None:
        """切换隐私模式（同步设置 config 和 signal_logger）。"""
        try:
            self._config.set_privacy_mode(enabled)
        except Exception:
            pass
        try:
            from evomap.pipeline.signal_logger import set_privacy_mode
            set_privacy_mode(enabled)
        except Exception:
            pass
        logger.info("隐私模式已切换: %s", "启用" if enabled else "关闭")

    def _switch_persona_by_name(self, name: str) -> str:
        """通过人格名称切换人格（CLI /persona 命令调用）。

        匹配顺序：精确 ID → 精确名称 → 名称包含（不区分大小写）。
        """
        name = name.strip()
        if not name:
            return "用法: /persona <人格名称>（如 猫娘、商务助手）"
        if self._candidate_gen is None:
            return "候选生成器尚未初始化，请稍后再试"
        try:
            personas = self._config.list_personas()
            # 1. 精确 ID 匹配
            for pid, pname in personas:
                if pid.lower() == name.lower():
                    self._candidate_gen.switch_persona(pid)
                    return f"已切换人格: {pname}（id={pid}）"
            # 2. 精确名称匹配
            for pid, pname in personas:
                if pname == name:
                    self._candidate_gen.switch_persona(pid)
                    return f"已切换人格: {pname}（id={pid}）"
            # 3. 名称包含匹配
            for pid, pname in personas:
                if name in pname or pname in name:
                    self._candidate_gen.switch_persona(pid)
                    return f"已切换人格: {pname}（id={pid}）"
            return f"未找到人格: {name}。可用: {', '.join(p[1] for p in personas)}"
        except Exception as e:
            return f"切换人格失败: {e}"

    async def _export_data(self, fmt: str = "json", data_type: str = "all") -> str:
        """导出 memory/信号/进化产物数据。

        Args:
            fmt: 输出格式 (json/markdown)。
            data_type: 数据类型 (all/memory/signals/genes)。

        Returns:
            导出结果描述（含导出文件路径）。
        """
        try:
            from inputmethod.tools.data_exporter import export_all
            output_path = export_all(
                fmt=fmt,
                data_type=data_type,
                memory_path=self._config.memory_storage_path,
            )
            return f"已导出数据（{data_type}, {fmt}）到: {output_path}"
        except Exception as e:
            logger.exception("导出数据失败: %s", e)
            return f"导出失败: {e}"

    def _show_history_panel(self) -> None:
        """打开历史记录面板（对话/信号/进化产物三标签页）。"""
        try:
            from inputmethod.ui.history_panel import HistoryPanel
            if self._history_panel is None:
                self._history_panel = HistoryPanel(
                    memory_path=self._config.memory_storage_path,
                    parent=None,  # 独立窗口
                )
            else:
                self._history_panel.refresh()
            self._history_panel.show()
            self._history_panel.raise_()
            self._history_panel.activateWindow()
        except Exception as e:
            logger.exception("打开历史面板失败: %s", e)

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
            kw_path = Path(self._config.memory_storage_path) / "route_keywords.json"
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
            log_dir = Path(self._config.memory_storage_path)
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
        # 仅当没有后台 OpenHuman 处理项时才恢复 idle
        if not self._task_overlay.has_pending():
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
