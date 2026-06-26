"""数据导出工具 — 将 memory/信号/进化产物导出为 JSON 或 Markdown。

支持的数据类型：
    - all: 导出所有数据（memory + signals + genes）
    - memory: 对话记录（sessions/ 和 archives/）
    - signals: 用户行为信号（user_signals.jsonl + route_log.jsonl）
    - genes: 进化产物（route_keywords.json + persona_overrides 等）

支持的输出格式：
    - json: 结构化 JSON，便于程序读取和迁移
    - markdown: 人类可读的 Markdown 文档，便于审阅和备份

用法:
    # 通过 CLI 命令
    /export                          # 默认导出全部为 JSON
    /export markdown                 # 导出全部为 Markdown
    /export json signals             # 仅导出信号为 JSON
    /export markdown memory          # 仅导出对话为 Markdown

    # 通过 Python API
    from inputmethod.tools.data_exporter import export_all
    output_path = export_all(fmt="markdown", data_type="all", memory_path="./data/memory")

输出位置: data/memory/exports/ 目录下，文件名带时间戳。
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def _timestamp() -> str:
    """生成时间戳字符串（用于文件名）。"""
    return time.strftime("%Y%m%d_%H%M%S")


def _ensure_exports_dir(memory_path: str | Path) -> Path:
    """确保导出目录存在。"""
    exports_dir = Path(memory_path) / "exports"
    exports_dir.mkdir(parents=True, exist_ok=True)
    return exports_dir


def _read_jsonl(file_path: Path) -> list[dict]:
    """读取 JSONL 文件，返回 dict 列表。"""
    if not file_path.exists():
        return []
    result = []
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    result.append(json.loads(line))
                except Exception:
                    continue
    except Exception as e:
        logger.warning("读取 JSONL 失败 %s: %s", file_path, e)
    return result


def _read_json(file_path: Path) -> Any:
    """读取 JSON 文件。"""
    if not file_path.exists():
        return None
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        logger.warning("读取 JSON 失败 %s: %s", file_path, e)
        return None


def _collect_memory(memory_path: Path) -> dict:
    """收集对话记忆数据。"""
    data = {
        "sessions": {},
        "archives": {},
    }
    sessions_dir = memory_path / "sessions"
    if sessions_dir.exists():
        for f in sessions_dir.glob("*.jsonl"):
            data["sessions"][f.stem] = _read_jsonl(f)

    archives_dir = memory_path / "archives"
    if archives_dir.exists():
        for f in archives_dir.glob("*.jsonl"):
            data["archives"][f.stem] = _read_jsonl(f)

    return data


def _collect_signals(memory_path: Path) -> dict:
    """收集用户行为信号数据。"""
    return {
        "user_signals": _read_jsonl(memory_path / "user_signals.jsonl"),
        "route_log": _read_jsonl(memory_path / "route_log.jsonl"),
        "signal_stats": _read_json(memory_path / "signal_stats.json"),
    }


def _collect_genes(memory_path: Path) -> dict:
    """收集进化产物数据。"""
    return {
        "route_keywords": _read_json(memory_path / "route_keywords.json"),
        "persona_overrides": _read_json(memory_path / "persona_overrides.json"),
        "evolution_history": _read_jsonl(memory_path / "evolution_history.jsonl"),
    }


def _collect_all(memory_path: Path) -> dict:
    """收集所有数据。"""
    return {
        "memory": _collect_memory(memory_path),
        "signals": _collect_signals(memory_path),
        "genes": _collect_genes(memory_path),
    }


def _render_memory_markdown(data: dict) -> str:
    """渲染 memory 数据为 Markdown。"""
    lines = ["# 对话记忆导出", ""]
    for category in ("sessions", "archives"):
        cat_data = data.get(category, {})
        if not cat_data:
            continue
        lines.append(f"## {category}（{len(cat_data)} 个）")
        lines.append("")
        for name, messages in cat_data.items():
            lines.append(f"### {name}（{len(messages)} 条消息）")
            lines.append("")
            for msg in messages:
                role = msg.get("role", "?")
                content = msg.get("content", "")[:200]
                ts = msg.get("timestamp", "")
                lines.append(f"- **{role}** ({ts}): {content}")
            lines.append("")
    return "\n".join(lines)


def _render_signals_markdown(data: dict) -> str:
    """渲染信号数据为 Markdown。"""
    lines = ["# 用户行为信号导出", ""]

    user_signals = data.get("user_signals", [])
    lines.append(f"## user_signals（{len(user_signals)} 条）")
    lines.append("")
    if user_signals:
        # 按类型分组统计
        type_counts: dict[str, int] = {}
        for s in user_signals:
            t = s.get("type", "unknown")
            type_counts[t] = type_counts.get(t, 0) + 1
        lines.append("### 类型统计")
        for t, c in sorted(type_counts.items(), key=lambda x: -x[1]):
            lines.append(f"- {t}: {c}")
        lines.append("")
        lines.append("### 最近 20 条")
        for s in user_signals[-20:]:
            ts = s.get("timestamp", "")
            t = s.get("type", "")
            preview = {k: v for k, v in s.items()
                       if k not in ("timestamp", "type") and v}
            lines.append(f"- `{ts}` **{t}**: {json.dumps(preview, ensure_ascii=False)[:120]}")
        lines.append("")

    route_log = data.get("route_log", [])
    lines.append(f"## route_log（{len(route_log)} 条）")
    lines.append("")
    if route_log:
        lines.append("### 最近 20 条路由决策")
        for r in route_log[-20:]:
            ts = r.get("timestamp", "")
            msg = r.get("message_preview", "")[:50]
            route = r.get("route", "?")
            elapsed = r.get("elapsed", 0)
            fallback = r.get("fallback_reason", "")
            line = f"- `{ts}` {route} ({elapsed}s) msg={msg}"
            if fallback:
                line += f" fallback={fallback}"
            lines.append(line)
        lines.append("")

    stats = data.get("signal_stats")
    if stats:
        lines.append("## signal_stats")
        lines.append("")
        lines.append("```json")
        lines.append(json.dumps(stats, ensure_ascii=False, indent=2))
        lines.append("```")
        lines.append("")

    return "\n".join(lines)


def _render_genes_markdown(data: dict) -> str:
    """渲染进化产物为 Markdown。"""
    lines = ["# 进化产物导出", ""]

    rk = data.get("route_keywords")
    if rk:
        lines.append("## route_keywords（路由进化关键词）")
        lines.append("")
        lines.append("```json")
        lines.append(json.dumps(rk, ensure_ascii=False, indent=2))
        lines.append("```")
        lines.append("")

    po = data.get("persona_overrides")
    if po:
        lines.append("## persona_overrides（人格进化覆盖）")
        lines.append("")
        lines.append("```json")
        lines.append(json.dumps(po, ensure_ascii=False, indent=2))
        lines.append("```")
        lines.append("")

    eh = data.get("evolution_history", [])
    if eh:
        lines.append(f"## evolution_history（{len(eh)} 条进化记录）")
        lines.append("")
        for e in eh[-20:]:
            ts = e.get("timestamp", "")
            t = e.get("type", "")
            lines.append(f"- `{ts}` **{t}**: {json.dumps(e, ensure_ascii=False)[:200]}")
        lines.append("")

    return "\n".join(lines)


def _render_all_markdown(data: dict) -> str:
    """渲染全部数据为 Markdown。"""
    parts = [
        f"# AI 输入法数据导出",
        "",
        f"导出时间: {time.strftime('%Y-%m-%d %H:%M:%S')}",
        "",
        "---",
        "",
    ]
    if "memory" in data:
        parts.append(_render_memory_markdown(data["memory"]))
        parts.append("---")
        parts.append("")
    if "signals" in data:
        parts.append(_render_signals_markdown(data["signals"]))
        parts.append("---")
        parts.append("")
    if "genes" in data:
        parts.append(_render_genes_markdown(data["genes"]))
    return "\n".join(parts)


def export_all(
    fmt: str = "json",
    data_type: str = "all",
    memory_path: str | Path = "./data/memory",
) -> str:
    """导出数据到文件。

    Args:
        fmt: 输出格式 (json/markdown)。
        data_type: 数据类型 (all/memory/signals/genes)。
        memory_path: memory 根目录路径。

    Returns:
        导出文件的绝对路径。

    Raises:
        ValueError: 不支持的格式或数据类型。
    """
    fmt = fmt.lower()
    data_type = data_type.lower()

    if fmt not in ("json", "markdown", "md"):
        raise ValueError(f"不支持的格式: {fmt}（支持: json, markdown）")
    if data_type not in ("all", "memory", "signals", "genes"):
        raise ValueError(f"不支持的数据类型: {data_type}（支持: all, memory, signals, genes）")

    memory_path = Path(memory_path)
    exports_dir = _ensure_exports_dir(memory_path)
    ts = _timestamp()

    # 收集数据
    if data_type == "all":
        data = _collect_all(memory_path)
    elif data_type == "memory":
        data = _collect_memory(memory_path)
    elif data_type == "signals":
        data = _collect_signals(memory_path)
    elif data_type == "genes":
        data = _collect_genes(memory_path)
    else:
        raise ValueError(f"不支持的数据类型: {data_type}")

    # 渲染并写入文件
    ext = "md" if fmt in ("markdown", "md") else "json"
    filename = f"export_{data_type}_{ts}.{ext}"
    output_path = exports_dir / filename

    if fmt == "json":
        content = json.dumps(data, ensure_ascii=False, indent=2)
    else:
        if data_type == "all":
            content = _render_all_markdown(data)
        elif data_type == "memory":
            content = _render_memory_markdown(data)
        elif data_type == "signals":
            content = _render_signals_markdown(data)
        elif data_type == "genes":
            content = _render_genes_markdown(data)

    output_path.write_text(content, encoding="utf-8")
    logger.info("数据已导出: %s (%d 字节)", output_path, len(content))
    return str(output_path.resolve())
