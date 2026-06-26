"""Evolver 进化引擎适配器。

管理 Evolver 子进程的生命周期，解析进化产物。

依赖上游模块（不修改）:
    evolver/index.js — CLI 入口: node index.js --loop (守护进程), node index.js (单次)
    evolver/src/evolve.js — 进化管道 (由 CLI 自动调用)
    evolver/src/gep/assetStore.js — 输出 genes.json, capsules.json, events.jsonl
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


class EvolverAdapter:
    """Evolver 进化引擎适配器。

    调用示例::

        evolver = EvolverAdapter("./evolver", "./data/memory", "balanced")
        await evolver.start_daemon()
        genes = await evolver.poll_genes()
    """

    def __init__(
        self,
        evolver_path: str,
        memory_dir: str,
        strategy: str = "balanced",
        a2a_hub_url: str = "",
    ):
        self._evolver_path = Path(evolver_path)
        self._memory_dir = Path(memory_dir)
        self._strategy = strategy
        self._a2a_hub_url = a2a_hub_url

        # 子进程引用
        self._process: asyncio.subprocess.Process | None = None
        self._running = False
        self._stop_event = asyncio.Event()

        # 进化产物目录（Evolver 在工作目录中输出）
        self._genes_path = self._evolver_path / "genes.json"
        self._capsules_path = self._evolver_path / "capsules.json"
        self._events_path = self._evolver_path / "events.jsonl"

    # ========== 守护进程管理 ==========
    # 来源: evolver index.js --loop

    async def start_daemon(self) -> None:
        """启动 Evolver --loop 守护进程。

        以子进程方式运行，环境变量控制进化行为。
        """
        if self._running:
            logger.warning("Evolver 守护进程已在运行")
            return

        # 校验 evolver_path 是真实目录且包含 index.js，防止路径注入
        index_js = self._evolver_path / "index.js"
        if not self._evolver_path.is_dir() or not index_js.is_file():
            logger.error(
                "Evolver 路径无效: %s（缺少 index.js），拒绝启动子进程",
                self._evolver_path,
            )
            raise FileNotFoundError(
                f"Evolver 路径无效或缺少 index.js: {self._evolver_path}"
            )

        # 确保内存目录存在
        self._memory_dir.mkdir(parents=True, exist_ok=True)

        # 构建环境变量
        env = os.environ.copy()
        env["MEMORY_DIR"] = str(self._memory_dir.resolve())
        env["EVOLVE_STRATEGY"] = self._strategy
        env["A2A_HUB_URL"] = self._a2a_hub_url
        env["EVOMAP_PROXY"] = "0"

        # 传递 A2A 节点凭据（从 ~/.evomap/ 读取，参与 Hub 自进化网络）
        self._inject_a2a_credentials(env)

        # 启动子进程
        logger.info("启动 Evolver 守护进程: %s --loop", self._evolver_path)
        self._process = await asyncio.create_subprocess_exec(
            "node",
            str(self._evolver_path / "index.js"),
            "--loop",
            cwd=str(self._evolver_path),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._running = True
        self._stop_event.clear()

        # 后台读取 stdout/stderr
        asyncio.create_task(self._read_output())

    async def stop_daemon(self) -> None:
        """停止 Evolver 守护进程。"""
        if not self._running or self._process is None:
            return

        logger.info("停止 Evolver 守护进程...")
        self._stop_event.set()
        self._running = False

        try:
            if self._process.returncode is None:
                # Windows 上使用 terminate
                self._process.terminate()
                try:
                    await asyncio.wait_for(self._process.wait(), timeout=10)
                except asyncio.TimeoutError:
                    logger.warning("Evolver 未响应 SIGTERM，强制终止")
                    self._process.kill()
                    await self._process.wait()
        except Exception as e:
            logger.error("停止 Evolver 失败: %s", e)

        self._process = None
        logger.info("Evolver 守护进程已停止")

    def is_running(self) -> bool:
        """检查 Evolver 守护进程是否在运行。"""
        return self._running and self._process is not None and self._process.returncode is None

    async def _read_output(self):
        """后台读取子进程 stdout/stderr。

        同时 drain stderr 防止管道缓冲区满导致子进程写阻塞假死；
        异常记录到日志而非静默吞掉，便于排查子进程崩溃。
        """
        if self._process is None:
            return
        # 在独立 task 中 drain stderr，避免管道缓冲区满阻塞子进程
        asyncio.create_task(self._drain_stderr())
        try:
            while self._running and self._process.returncode is None:
                if self._process.stdout:
                    line = await asyncio.wait_for(
                        self._process.stdout.readline(), timeout=1.0
                    )
                    if line:
                        logger.debug("[evolver] %s", line.decode(errors="replace").rstrip())
                    else:
                        break
        except asyncio.TimeoutError:
            pass
        except Exception as e:
            logger.warning("读取 Evolver stdout 失败: %s", e)

    async def _drain_stderr(self):
        """持续读取子进程 stderr，避免管道缓冲区满导致子进程阻塞。"""
        if self._process is None or self._process.stderr is None:
            return
        try:
            while self._running and self._process.returncode is None:
                line = await asyncio.wait_for(
                    self._process.stderr.readline(), timeout=1.0
                )
                if line:
                    logger.debug("[evolver stderr] %s", line.decode(errors="replace").rstrip())
                else:
                    break
        except asyncio.TimeoutError:
            pass
        except Exception as e:
            logger.debug("读取 Evolver stderr 失败: %s", e)

    # ========== 单次进化 ==========
    # 来源: evolver CLI 单次运行

    async def run_once(self) -> str:
        """运行单次进化并返回 stdout 输出。

        Returns:
            Evolver 的 stdout 输出文本。
        """
        logger.info("运行单次进化...")
        env = os.environ.copy()
        env["MEMORY_DIR"] = str(self._memory_dir.resolve())
        env["EVOLVE_STRATEGY"] = self._strategy
        env["A2A_HUB_URL"] = self._a2a_hub_url
        env["EVOMAP_PROXY"] = "0"

        # 传递 A2A 节点凭据
        self._inject_a2a_credentials(env)

        proc = await asyncio.create_subprocess_exec(
            "node",
            str(self._evolver_path / "index.js"),
            cwd=str(self._evolver_path),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await proc.communicate()
        if proc.returncode != 0:
            logger.error("Evolver 运行失败: %s", stderr.decode()[:500])
        return stdout.decode()

    # ========== 进化产物消费 ==========
    # 来源: evolver gep/assetStore.js 输出文件

    async def poll_genes(self) -> list[dict]:
        """轮询 genes.json 获取最新进化基因列表。

        Returns:
            Gene 列表，每个 Gene 含 type 和 content 字段。
        """
        return self._read_json(self._genes_path)

    async def poll_capsules(self) -> list[dict]:
        """轮询 capsules.json 获取成功进化快照。

        Returns:
            Capsule 列表。
        """
        return self._read_json(self._capsules_path)

    async def poll_events(self, since: str | None = None) -> list[dict]:
        """轮询 events.jsonl 获取进化事件日志。

        Args:
            since: 可选，只返回此时间戳之后的事件。

        Returns:
            进化事件列表。
        """
        try:
            if not self._events_path.exists():
                return []
            events = []
            with open(self._events_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        evt = json.loads(line)
                        if since and evt.get("timestamp", "") <= since:
                            continue
                        events.append(evt)
                    except json.JSONDecodeError:
                        continue
            return events
        except (OSError, json.JSONDecodeError) as e:
            logger.warning("读取进化事件失败: %s", e)
            return []

    # ========== 辅助方法 ==========

    def _inject_a2a_credentials(self, env: dict) -> None:
        """从 ~/.evomap/ 读取节点凭据，注入到环境变量。

        A2A 协议需要 A2A_NODE_ID 和 A2A_NODE_SECRET 才能参与 Hub 网络。
        evolver 的 a2aProtocol.js 也会自动读取 ~/.evomap/node_id，
        但 A2A_NODE_SECRET 需要通过环境变量传递。

        出于安全考虑，日志中不输出任何凭据片段（即使是 debug 级别）。
        """
        evomap_dir = Path.home() / ".evomap"
        node_id_file = evomap_dir / "node_id"
        node_secret_file = evomap_dir / "node_secret"

        try:
            if node_id_file.exists() and not env.get("A2A_NODE_ID"):
                node_id = node_id_file.read_text(encoding="utf-8").strip()
                if node_id:
                    env["A2A_NODE_ID"] = node_id
                    logger.debug("A2A_NODE_ID 已从文件注入")
        except Exception as e:
            logger.warning("读取 node_id 失败: %s", e)

        try:
            if node_secret_file.exists() and not env.get("A2A_NODE_SECRET"):
                node_secret = node_secret_file.read_text(encoding="utf-8").strip()
                if node_secret:
                    env["A2A_NODE_SECRET"] = node_secret
                    logger.debug("A2A_NODE_SECRET 已从文件注入")
        except Exception as e:
            logger.warning("读取 node_secret 失败: %s", e)

    @staticmethod
    def _read_json(path: Path) -> list[dict]:
        """安全读取 JSON 文件。"""
        try:
            if not path.exists():
                return []
            text = path.read_text(encoding="utf-8").strip()
            if not text:
                return []
            data = json.loads(text)
            if isinstance(data, list):
                return data
            if isinstance(data, dict):
                # 可能被包裹在 {genes: [...]} 结构中
                for v in data.values():
                    if isinstance(v, list):
                        return v
                return [data]
            return []
        except (json.JSONDecodeError, OSError):
            return []
