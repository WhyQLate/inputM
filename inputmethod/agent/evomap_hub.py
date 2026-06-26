"""EvoMap Hub 资产查询模块。

当 LLM 和 OpenHuman 都无法处理用户请求时，通过 GEP-A2A 协议
查询 EvoMap Hub 中是否有相关资产（Gene/Capsule）能完成任务。

协议参考：test_search_token_strategy.py
Hub URL：https://evomap.ai
端点：/a2a/hello, /a2a/assets/search, /a2a/fetch
"""
from __future__ import annotations

import hashlib
import logging
import time
from pathlib import Path

logger = logging.getLogger(__name__)

# EvoMap Hub 地址
_HUB_URL = "https://evomap.ai"

# 凭证目录
_EVOMAP_DIR = Path.home() / ".evomap"


def _build_envelope(message_type: str, sender_id: str, payload: dict) -> dict:
    """构建 GEP-A2A 协议信封。"""
    message_id = (
        f"msg_{int(time.time() * 1000)}_"
        f"{hashlib.md5(str(time.time()).encode()).hexdigest()[:8]}"
    )
    timestamp = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
    return {
        "protocol": "gep-a2a",
        "protocol_version": "1.0.0",
        "message_type": message_type,
        "message_id": message_id,
        "sender_id": sender_id,
        "timestamp": timestamp,
        "payload": payload,
    }


def _load_credentials() -> tuple[str, str] | None:
    """加载 EvoMap Hub 凭证（node_id 和 node_secret）。

    Returns:
        (node_id, node_secret) 或 None（凭证缺失时）。
    """
    node_id_file = _EVOMAP_DIR / "node_id"
    node_secret_file = _EVOMAP_DIR / "node_secret"
    if not node_id_file.is_file() or not node_secret_file.is_file():
        logger.debug("EvoMap 凭证缺失，跳过 Hub 查询")
        return None
    try:
        node_id = node_id_file.read_text(encoding="utf-8").strip()
        node_secret = node_secret_file.read_text(encoding="utf-8").strip()
        if not node_id or not node_secret:
            return None
        return node_id, node_secret
    except Exception as e:
        logger.debug("读取 EvoMap 凭证失败: %s", e)
        return None


def _extract_signals(text: str) -> list[str]:
    """从用户意图文本中提取搜索信号。

    简单策略：按标点和空格分词，过滤过短词，去重。
    """
    import re
    # 按中英文标点和空格分词
    raw_tokens = re.split(r"[\s,，。.；;！!？?、/\\]+", text)
    signals = []
    seen = set()
    for token in raw_tokens:
        token = token.strip()
        if len(token) < 2:
            continue
        if token in seen:
            continue
        seen.add(token)
        signals.append(token)
    return signals[:8]  # 最多 8 个信号


def _score_item(item: dict, query: str) -> float:
    """对搜索结果打分：相关性 + confidence + success_streak + gdi_score。"""
    trigger = (item.get("trigger_text") or "").lower()
    content = ""
    payload = item.get("payload")
    if isinstance(payload, dict):
        content = (payload.get("content") or payload.get("summary") or "").lower()
        signals_match = payload.get("signals_match") or []
        if isinstance(signals_match, list):
            content += " " + " ".join(str(s).lower() for s in signals_match)
    text = f"{trigger} {content}"

    # 相关性：查询词在文本中出现的次数
    query_lower = query.lower()
    relevance = 0
    for token in _extract_signals(query_lower):
        if token in text:
            relevance += 1

    confidence = float(item.get("confidence") or 0)
    streak = float(item.get("success_streak") or 0)
    gdi = float(item.get("gdi_score") or 0)
    return relevance * 10 + confidence * 5 + streak * 3 + gdi * 0.5


def _extract_asset_text(item: dict) -> str | None:
    """从资产中提取可用的文本内容。"""
    # 直接 content 字段
    content = item.get("content")
    if isinstance(content, str) and content.strip():
        return content.strip()

    # payload.content 或 payload.summary
    payload = item.get("payload")
    if isinstance(payload, dict):
        content = payload.get("content") or payload.get("summary")
        if isinstance(content, str) and content.strip():
            return content.strip()
        # payload 可能是 JSON 字符串
        if isinstance(content, dict):
            import json
            try:
                return json.dumps(content, ensure_ascii=False)
            except Exception:
                pass

    # trigger_text 作为最后回退
    trigger = item.get("trigger_text")
    if isinstance(trigger, str) and trigger.strip():
        return trigger.strip()

    return None


async def search_hub_assets(
    query: str,
    timeout: float = 15.0,
    max_results: int = 5,
) -> list[dict]:
    """查询 EvoMap Hub 中与查询相关的资产。

    Args:
        query: 查询文本（用户意图）。
        timeout: HTTP 超时（秒）。
        max_results: 最大返回结果数。

    Returns:
        资产列表（按相关性打分排序），失败时返回空列表。
    """
    creds = _load_credentials()
    if creds is None:
        return []

    node_id, node_secret = creds
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {node_secret}",
    }

    signals = _extract_signals(query)
    if not signals:
        return []

    collected: dict[str, dict] = {}

    try:
        import httpx
    except ImportError:
        logger.debug("httpx 未安装，无法查询 EvoMap Hub")
        return []

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            # 1. hello 握手（快速失败检测）
            env_fingerprint = {
                "platform": "inputmethod",
                "node_type": "inputmethod",
            }
            hello_payload = {"env_fingerprint": env_fingerprint, "name": "inputmethod-node"}
            envelope = _build_envelope("hello", node_id, hello_payload)
            try:
                resp = await client.post(
                    f"{_HUB_URL}/a2a/hello", json=envelope, headers=headers
                )
                if resp.status_code != 200:
                    logger.debug("EvoMap Hub hello 失败: %d", resp.status_code)
                    return []
            except Exception as e:
                logger.debug("EvoMap Hub hello 异常: %s", e)
                return []

            # 2. GET /a2a/assets/search 逐个 signal 搜索
            for signal in signals:
                try:
                    resp = await client.get(
                        f"{_HUB_URL}/a2a/assets/search",
                        params={"signals": signal, "limit": 10, "node_id": node_id},
                        headers=headers,
                    )
                    if resp.status_code == 200:
                        data = resp.json()
                        items = (
                            data if isinstance(data, list)
                            else data.get("results", data.get("items", []))
                        )
                        for item in items:
                            aid = item.get("asset_id") or item.get("id")
                            if aid and aid not in collected:
                                collected[aid] = item
                except Exception:
                    continue

            # 3. POST /a2a/fetch 搜索 Capsule 和 Gene
            for asset_type in ("Capsule", "Gene"):
                fetch_payload = {
                    "asset_type": asset_type,
                    "local_id": f"im_{asset_type.lower()}_{int(time.time())}",
                    "signals": signals,
                    "search_only": True,
                }
                envelope = _build_envelope("fetch", node_id, fetch_payload)
                try:
                    resp = await client.post(
                        f"{_HUB_URL}/a2a/fetch", json=envelope, headers=headers
                    )
                    if resp.status_code == 200:
                        data = resp.json()
                        payload = data.get("payload", data)
                        results = payload.get("results", [])
                        for item in results:
                            aid = item.get("asset_id")
                            if aid and aid not in collected:
                                collected[aid] = item
                except Exception:
                    continue

    except Exception as e:
        logger.debug("EvoMap Hub 查询异常: %s", e)
        return []

    # 打分排序
    scored = sorted(
        collected.values(),
        key=lambda item: _score_item(item, query),
        reverse=True,
    )
    return scored[:max_results]


async def fetch_asset_content(
    asset_id: str,
    asset_type: str = "Capsule",
    timeout: float = 15.0,
) -> str | None:
    """精确拉取资产的完整内容。

    Args:
        asset_id: 资产 ID。
        asset_type: 资产类型（Capsule 或 Gene）。
        timeout: HTTP 超时（秒）。

    Returns:
        资产文本内容，失败时返回 None。
    """
    creds = _load_credentials()
    if creds is None:
        return None

    node_id, node_secret = creds
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {node_secret}",
    }

    try:
        import httpx
    except ImportError:
        return None

    atype = asset_type if asset_type in ("Capsule", "Gene") else "Capsule"
    fetch_payload = {
        "asset_type": atype,
        "local_id": f"im_full_{int(time.time())}",
        "asset_ids": [asset_id],
    }
    envelope = _build_envelope("fetch", node_id, fetch_payload)

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(
                f"{_HUB_URL}/a2a/fetch", json=envelope, headers=headers
            )
            if resp.status_code == 200:
                data = resp.json()
                payload = data.get("payload", data)
                results = payload.get("results", [])
                if results:
                    return _extract_asset_text(results[0])
    except Exception as e:
        logger.debug("EvoMap Hub 资产拉取异常: %s", e)

    return None


async def query_evomap_for_task(task: str, timeout: float = 15.0) -> str | None:
    """查询 EvoMap Hub 是否有资产能完成指定任务。

    组合搜索 + 拉取：先搜索相关资产，再拉取最佳资产的完整内容。

    Args:
        task: 任务描述（用户意图）。
        timeout: HTTP 超时（秒）。

    Returns:
        资产内容文本，如果没有相关资产则返回 None。
    """
    results = await search_hub_assets(task, timeout=timeout, max_results=5)
    if not results:
        logger.info("EvoMap Hub 未找到相关资产: %s", task[:50])
        return None

    best = results[0]
    best_aid = best.get("asset_id")
    best_type = best.get("asset_type", best.get("type", "Capsule"))

    logger.info(
        "EvoMap Hub 找到资产: %s (type=%s, score=%.1f)",
        best_aid, best_type, _score_item(best, task),
    )

    # 先尝试从搜索结果直接提取文本
    text = _extract_asset_text(best)
    if text:
        return text

    # 搜索结果无完整内容，精确拉取
    if best_aid:
        return await fetch_asset_content(best_aid, best_type, timeout=timeout)

    return None


# ========== 人格市场（Persona Gene Marketplace） ==========
# 人格定义为 Gene，格式：
#   {
#       "asset_type": "Gene",
#       "gene_type": "persona_definition",
#       "persona_id": "cat",
#       "name": "猫娘",
#       "style_hint": "句尾加\"喵\"...",
#       "payload": {
#           "content": "<完整 persona 定义 JSON>",
#           "signals": ["猫娘", "可爱"]
#       }
#   }


def _build_persona_gene(
    persona_id: str,
    name: str,
    style_hint: str,
    author: str = "",
) -> dict:
    """构建人格 Gene 信封。

    Args:
        persona_id: 人格 ID。
        name: 人格显示名称。
        style_hint: 风格提示文本。
        author: 作者标识（默认空）。

    Returns:
        Gene 字典，可上传到 Hub。
    """
    import json

    definition = {
        "persona_id": persona_id,
        "name": name,
        "style_hint": style_hint,
        "version": "1.0.0",
    }
    signals = _extract_signals(f"{name} {style_hint}")
    return {
        "asset_type": "Gene",
        "gene_type": "persona_definition",
        "persona_id": persona_id,
        "name": name,
        "style_hint": style_hint,
        "author": author,
        "trigger_text": f"人格: {name}",
        "payload": {
            "content": json.dumps(definition, ensure_ascii=False),
            "signals": signals,
            "summary": f"{name} 人格 — {style_hint[:80]}",
        },
        "confidence": 0.8,
        "tags": ["persona", "inputmethod", persona_id],
    }


async def upload_persona_gene(
    persona_id: str,
    name: str,
    style_hint: str,
    timeout: float = 20.0,
) -> dict | None:
    """上传人格 Gene 到 EvoMap Hub。

    Args:
        persona_id: 人格 ID。
        name: 人格显示名称。
        style_hint: 风格提示文本。
        timeout: HTTP 超时（秒）。

    Returns:
        Hub 返回的上传结果（含 asset_id），失败时返回 None。
    """
    creds = _load_credentials()
    if creds is None:
        logger.warning("EvoMap 凭证缺失，无法上传人格")
        return None

    node_id, node_secret = creds
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {node_secret}",
    }

    gene = _build_persona_gene(persona_id, name, style_hint, author=node_id)

    try:
        import httpx
    except ImportError:
        logger.warning("httpx 未安装，无法上传人格")
        return None

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            # 先 hello 握手
            hello_env = _build_envelope(
                "hello", node_id,
                {"env_fingerprint": {"platform": "inputmethod"},
                 "name": "inputmethod-node"},
            )
            try:
                resp = await client.post(
                    f"{_HUB_URL}/a2a/hello", json=hello_env, headers=headers
                )
                if resp.status_code != 200:
                    logger.warning("EvoMap Hub hello 失败: %d", resp.status_code)
                    return None
            except Exception as e:
                logger.warning("EvoMap Hub hello 异常: %s", e)
                return None

            # 上传 Gene（使用 publish 端点）
            publish_payload = {
                "asset_type": "Gene",
                "gene_type": "persona_definition",
                "local_id": f"im_persona_{persona_id}_{int(time.time())}",
                "gene": gene,
            }
            envelope = _build_envelope("publish", node_id, publish_payload)
            resp = await client.post(
                f"{_HUB_URL}/a2a/publish", json=envelope, headers=headers
            )
            if resp.status_code != 200:
                logger.warning(
                    "上传人格失败: %d %s", resp.status_code, resp.text[:200]
                )
                return None
            data = resp.json()
            payload = data.get("payload", data)
            logger.info("人格已上传到 Hub: %s → %s",
                        persona_id, payload.get("asset_id"))
            return payload
    except Exception as e:
        logger.warning("上传人格异常: %s", e)
        return None


async def search_persona_genes(
    query: str = "",
    timeout: float = 15.0,
    max_results: int = 10,
) -> list[dict]:
    """搜索 Hub 上的人格 Gene。

    Args:
        query: 搜索关键词（如 "猫娘"、"商务"、"傲娇"）。空则返回热门人格。
        timeout: HTTP 超时（秒）。
        max_results: 最大返回数。

    Returns:
        人格 Gene 列表，每项含 asset_id/name/style_hint/author。
    """
    # 复用通用搜索，但加上 persona_definition 标签过滤
    creds = _load_credentials()
    if creds is None:
        return []

    node_id, node_secret = creds
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {node_secret}",
    }

    # 组合查询信号：用户查询 + "persona_definition" 标签
    signals = _extract_signals(f"{query} persona_definition 人格")
    if not signals:
        signals = ["persona_definition"]

    try:
        import httpx
    except ImportError:
        return []

    collected: dict[str, dict] = {}
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            # hello
            hello_env = _build_envelope(
                "hello", node_id,
                {"env_fingerprint": {"platform": "inputmethod"},
                 "name": "inputmethod-node"},
            )
            try:
                resp = await client.post(
                    f"{_HUB_URL}/a2a/hello", json=hello_env, headers=headers
                )
                if resp.status_code != 200:
                    return []
            except Exception:
                return []

            # 搜索 Gene
            fetch_payload = {
                "asset_type": "Gene",
                "local_id": f"im_persona_search_{int(time.time())}",
                "signals": signals,
                "search_only": True,
                "tags_filter": ["persona_definition"],
            }
            envelope = _build_envelope("fetch", node_id, fetch_payload)
            try:
                resp = await client.post(
                    f"{_HUB_URL}/a2a/fetch", json=envelope, headers=headers
                )
                if resp.status_code == 200:
                    data = resp.json()
                    payload = data.get("payload", data)
                    results = payload.get("results", [])
                    for item in results:
                        # 仅保留 persona_definition 类型
                        if item.get("gene_type") != "persona_definition":
                            continue
                        aid = item.get("asset_id")
                        if aid and aid not in collected:
                            collected[aid] = item
            except Exception:
                pass
    except Exception as e:
        logger.debug("搜索人格异常: %s", e)
        return []

    # 转换为简化的列表
    personas = []
    for item in list(collected.values())[:max_results]:
        personas.append({
            "asset_id": item.get("asset_id"),
            "persona_id": item.get("persona_id", ""),
            "name": item.get("name", ""),
            "style_hint": item.get("style_hint", ""),
            "author": item.get("author", ""),
            "confidence": item.get("confidence", 0),
            "summary": (item.get("payload") or {}).get("summary", ""),
        })
    return personas


async def install_persona_gene(
    asset_id: str,
    config=None,
    timeout: float = 15.0,
) -> str | None:
    """从 Hub 下载人格 Gene 并安装到本地。

    安装步骤：
        1. 通过 /a2a/fetch 拉取完整 Gene 内容
        2. 解析 persona 定义（persona_id/name/style_hint）
        3. 写入本地 personas.json（通过 InputMethodConfig.add_custom_persona）

    Args:
        asset_id: Hub 上的资产 ID。
        config: InputMethodConfig 实例（None 时新建）。
        timeout: HTTP 超时（秒）。

    Returns:
        安装成功时返回 persona_id，失败返回 None。
    """
    content = await fetch_asset_content(asset_id, asset_type="Gene", timeout=timeout)
    if not content:
        logger.warning("拉取人格 Gene 失败: %s", asset_id)
        return None

    # 解析 persona 定义
    import json
    try:
        definition = json.loads(content)
    except Exception:
        # content 可能不是 JSON，尝试从 Gene 字段重建
        logger.warning("人格 Gene 内容非 JSON: %s", content[:200])
        return None

    persona_id = definition.get("persona_id")
    name = definition.get("name")
    style_hint = definition.get("style_hint")
    if not (persona_id and name and style_hint):
        logger.warning("人格定义不完整: id=%s name=%s", persona_id, name)
        return None

    # 确保不与内置人格冲突
    if config is None:
        from inputmethod.config import InputMethodConfig
        config = InputMethodConfig()

    # 添加前缀避免冲突（Hub 上的人格可能与本地 ID 冲突）
    local_id = f"hub_{persona_id}" if not persona_id.startswith("hub_") else persona_id

    success = config.add_custom_persona(local_id, name, style_hint)
    if not success:
        # 已存在，尝试覆盖（先删除再添加）
        config.remove_custom_persona(local_id)
        config.add_custom_persona(local_id, name, style_hint)

    logger.info("人格已安装: %s (%s) → %s", asset_id, name, local_id)
    return local_id
