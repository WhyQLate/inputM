"""路由进化器：分析路由日志，进化路由关键词。

根据 route_log.jsonl 中的记录，找出误判模式（如某些关键词导致误路由到
OpenHuman，然后回退到 LLM），并调整路由关键词列表。

进化产物保存在 route_keywords.json 中，供 _should_use_openhuman 读取。
Evolver（Node.js）通过 MEMORY_DIR 也能读取这些文件，进一步进化路由策略。
"""
import json
import logging
import re
import time
from collections import Counter
from pathlib import Path

logger = logging.getLogger(__name__)

# 默认 OpenHuman 触发关键词（与 app.py 中 _should_use_openhuman 保持一致）
_DEFAULT_OPENHUMAN_KEYWORDS = [
    # URL
    "http://", "https://",
    # 执行命令
    "执行", "运行", "命令", "终端", "shell", "cmd",
    "execute", "run command", "terminal",
    # EvoMap 操作
    "evomap", "注册节点", "register node", "claim", "认领",
    "节点注册", "node register", "node claim",
    # 文件操作
    "读取文件", "写入文件", "read file", "write file",
    "打开文件", "open file", "保存文件", "save file",
    # API 调用
    "调用 api", "call api", "发送请求", "send request", "http request",
]


class RouteEvolver:
    """路由进化器：分析路由日志，进化路由关键词。

    工作流程：
    1. 读取 route_log.jsonl 中的路由记录
    2. 找出误判模式（路由到 OpenHuman 但回退到 LLM）
    3. 提取误判消息中的高频词
    4. 从 OpenHuman 触发关键词中移除误判关键词
    5. 保存进化后的关键词到 route_keywords.json
    """

    def __init__(self, memory_dir: str | Path = "data/memory"):
        self._memory_dir = Path(memory_dir)
        self._log_path = self._memory_dir / "route_log.jsonl"
        self._keywords_path = self._memory_dir / "route_keywords.json"

    def evolve(self) -> dict:
        """分析路由日志，进化路由关键词。

        Returns:
            进化后的关键词配置：
            {
                "openhuman_keywords": [...],
                "llm_keywords": [...],
                "bad_keywords": [...],
                "stats": {...}
            }
        """
        entries = self._read_log()
        if not entries:
            logger.info("路由日志为空，跳过进化")
            return self._load_config()

        # 分析误判：路由到 OpenHuman 但回退到 LLM
        misroutes = [
            e for e in entries
            if e.get("route") == "openhuman" and e.get("fallback_reason")
        ]

        # 成功路由：路由到 OpenHuman 且没有回退
        success_routes = [
            e for e in entries
            if e.get("route") == "openhuman" and not e.get("fallback_reason")
        ]

        # 提取误判消息中的高频词
        bad_keywords = self._extract_bad_keywords(misroutes)

        # 加载当前配置
        config = self._load_config()

        # 从 OpenHuman 触发关键词中移除误判关键词
        original_count = len(config["openhuman_keywords"])
        config["openhuman_keywords"] = [
            kw for kw in config["openhuman_keywords"]
            if kw.lower() not in {bk.lower() for bk in bad_keywords}
        ]
        # 合并默认关键词中尚未被移除的
        for kw in _DEFAULT_OPENHUMAN_KEYWORDS:
            if kw.lower() not in {bk.lower() for bk in bad_keywords}:
                if kw not in config["openhuman_keywords"]:
                    config["openhuman_keywords"].append(kw)

        # 将误判关键词加入 LLM 关键词（强制走 LLM）
        for bk in bad_keywords:
            if bk not in config["llm_keywords"]:
                config["llm_keywords"].append(bk)

        config["bad_keywords"] = bad_keywords
        config["stats"] = {
            "total_routes": len(entries),
            "misroutes": len(misroutes),
            "success_routes": len(success_routes),
            "keywords_removed": original_count - len(config["openhuman_keywords"]),
            "evolved_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }

        self._save_config(config)
        logger.info(
            "路由进化完成: %d 条记录, %d 误判, 移除 %d 关键词",
            len(entries), len(misroutes),
            config["stats"]["keywords_removed"],
        )
        return config

    def _extract_bad_keywords(self, misroutes: list[dict]) -> list[str]:
        """从误判消息中提取高频词作为误判关键词。

        只提取出现 >= 2 次的词，避免偶发误判。
        """
        word_counter = Counter()
        for entry in misroutes:
            msg = entry.get("message_preview", "").lower()
            # 简单分词：按空格和标点分割
            words = re.findall(r"[\w\u4e00-\u9fff]+", msg)
            for word in words:
                if len(word) >= 2:
                    word_counter[word] += 1

        # 只保留出现 >= 2 次的词
        return [kw for kw, count in word_counter.items() if count >= 2]

    def get_openhuman_keywords(self) -> list[str]:
        """获取当前进化后的 OpenHuman 触发关键词。"""
        config = self._load_config()
        return config.get("openhuman_keywords", _DEFAULT_OPENHUMAN_KEYWORDS)

    def get_llm_keywords(self) -> list[str]:
        """获取强制走 LLM 的关键词（进化产生的误判关键词）。"""
        config = self._load_config()
        return config.get("llm_keywords", [])

    def _read_log(self) -> list[dict]:
        """读取路由日志，并对每条记录做字段校验。

        投毒防护：仅保留结构合法的条目，过滤掉被篡改或异常的记录，
        防止恶意日志影响路由关键词进化。
        """
        if not self._log_path.exists():
            return []
        entries = []
        try:
            with open(self._log_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if self._validate_entry(entry):
                        entries.append(entry)
        except Exception as e:
            logger.warning("读取路由日志失败: %s", e)
        return entries

    @staticmethod
    def _validate_entry(entry) -> bool:
        """校验单条路由日志的字段类型与取值。

        必须为 dict，且包含合法的 route 字段；可选字段需类型匹配。
        不合法的条目会被丢弃，避免污染进化结果。
        """
        if not isinstance(entry, dict):
            return False
        route = entry.get("route")
        if route not in ("llm", "openhuman"):
            return False
        # 可选字段类型校验
        if "message_preview" in entry and not isinstance(
            entry["message_preview"], str
        ):
            return False
        if "fallback_reason" in entry and not isinstance(
            entry["fallback_reason"], str
        ):
            return False
        if "elapsed" in entry and not isinstance(entry["elapsed"], (int, float)):
            return False
        return True

    def _load_config(self) -> dict:
        """加载关键词配置，不存在则返回默认配置。"""
        if self._keywords_path.exists():
            try:
                with open(self._keywords_path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception as e:
                logger.warning("读取关键词配置失败: %s", e)
        return {
            "openhuman_keywords": list(_DEFAULT_OPENHUMAN_KEYWORDS),
            "llm_keywords": [],
            "bad_keywords": [],
        }

    def _save_config(self, config: dict) -> None:
        """保存关键词配置。"""
        self._memory_dir.mkdir(parents=True, exist_ok=True)
        with open(self._keywords_path, "w", encoding="utf-8") as f:
            json.dump(config, f, ensure_ascii=False, indent=2)
