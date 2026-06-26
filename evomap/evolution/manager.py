"""进化管理器 — 管理 Evolver 守护进程生命周期和产物消费循环。

负责:
- 启动/停止 Evolver --loop 守护进程
- 定期轮询进化产物 (genes.json)
- 将产物交给 EvolutionConsumer 处理

依赖: evolver_adapter.EvolverAdapter, consumer.EvolutionConsumer
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
from collections import OrderedDict

from ..adapters.evolver_adapter import EvolverAdapter
from .consumer import EvolutionConsumer

logger = logging.getLogger(__name__)


class EvolutionManager:
    """进化循环管理器。

    调用示例::

        manager = EvolutionManager(evolver, consumer)
        await manager.start()
        # ... 运行中 ...
        await manager.stop()
    """

    def __init__(
        self,
        evolver: EvolverAdapter,
        consumer: EvolutionConsumer,
        poll_interval: int = 300,  # 默认 5 分钟
    ):
        self.evolver = evolver
        self.consumer = consumer
        self._poll_interval = poll_interval
        self._poll_task: asyncio.Task | None = None
        self._running = False
        # 用 OrderedDict 做去重 + FIFO 截断，避免 set 无序导致截断时随机丢弃
        self._last_processed_genes: OrderedDict[str, None] = OrderedDict()

    async def start(self) -> bool:
        """启动进化管理器。

        1. 尝试启动 Evolver 守护进程
        2. 如果 Evolver 不可用，降级为静默模式
        3. 启动产物轮询循环

        Returns:
            True 如果进化功能已启用。
        """
        if self._running:
            logger.warning("进化管理器已在运行")
            return True

        self._running = True

        try:
            await self.evolver.start_daemon()
            logger.info("进化管理器已启动: strategy=%s", self.evolver._strategy)
        except FileNotFoundError:
            logger.warning(
                "Evolver 不可用（Node.js 未安装或 CLI 不存在），进化功能已降级"
            )
            self._running = False
            return False
        except Exception as e:
            logger.error("启动 Evolver 失败: %s", e)
            self._running = False
            return False

        # 启动产物消费循环
        self._poll_task = asyncio.create_task(self._consumption_loop())
        return True

    async def stop(self) -> None:
        """优雅关闭进化管理器。"""
        if not self._running:
            return

        logger.info("正在停止进化管理器...")
        self._running = False

        if self._poll_task and not self._poll_task.done():
            self._poll_task.cancel()
            try:
                await self._poll_task
            except asyncio.CancelledError:
                pass
            self._poll_task = None

        await self.evolver.stop_daemon()
        logger.info("进化管理器已停止")

    async def _consumption_loop(self) -> None:
        """后台循环：定期轮询 genes.json 并消费进化产物。"""
        logger.info(
            "产物消费循环已启动，轮询间隔: %ds", self._poll_interval
        )
        while self._running:
            try:
                await self._poll_and_consume()
                await asyncio.sleep(self._poll_interval)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error("产物消费循环异常: %s", e)
                await asyncio.sleep(10)  # 错误后短暂等待

    async def _poll_and_consume(self) -> None:
        """单次轮询 + 消费。"""
        try:
            genes = await self.evolver.poll_genes()
        except Exception as e:
            logger.debug("轮询 genes.json 失败: %s", e)
            return

        if not genes:
            return

        # 过滤已处理的 genes
        new_genes = []
        for gene in genes:
            gene_hash = _hash_gene(gene)
            if gene_hash not in self._last_processed_genes:
                new_genes.append(gene)
                self._last_processed_genes[gene_hash] = None

        if new_genes:
            logger.info("发现 %d 个新进化基因", len(new_genes))
            try:
                await self.consumer.consume_genes(new_genes)
            except Exception as e:
                logger.error("消费进化产物失败: %s", e)

        # 限制内存中已处理集合大小：OrderedDict 保持插入顺序，
        # 截断时丢弃最旧的一半（FIFO），而非 set 的随机丢弃
        if len(self._last_processed_genes) > 10000:
            keep = OrderedDict(list(self._last_processed_genes.items())[-5000:])
            self._last_processed_genes = keep


def _hash_gene(gene: dict) -> str:
    """生成 gene 的稳定哈希用于跨进程去重。

    使用 sha256 而非内建 hash()，避免 PYTHONHASHSEED 随机化导致
    重启后去重失效、基因被重复消费、prompt 无限膨胀。
    """
    raw = (
        str(gene.get("id", ""))
        + str(gene.get("type", ""))
        + str(gene.get("content", ""))[:200]
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()
