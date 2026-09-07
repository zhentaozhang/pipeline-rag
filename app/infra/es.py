"""Elasticsearch 客户端（关键词检索 + IK 分词）"""

from typing import Any

import httpx
import structlog
from elasticsearch import AsyncElasticsearch

from app.config import get_settings
from app.infra.circuit_breaker import CircuitBreaker, CircuitBreakerConfig, CircuitBreakerRegistry

logger = structlog.get_logger(__name__)
settings = get_settings()

_es: AsyncElasticsearch | None = None
_es_breaker = CircuitBreakerRegistry.get_or_register(
    "es",
    CircuitBreakerConfig(
        name="es",
        failure_threshold=settings.circuit_breaker.llm_failure_threshold,
        recovery_timeout=settings.circuit_breaker.llm_recovery_timeout,
        timeout=settings.circuit_breaker.default_timeout,
    ),
)

# 文档 Embedding 分块的 ES 索引名（B1-4：读 ES_KEYWORD_INDEX_NAME，留空按 index_prefix 派生）
CHUNK_INDEX = settings.es.keyword_index_name


async def init_es() -> None:
    """在 lifespan 启动时调用"""
    global _es
    # ES 有两条独立的超时线：连接（TCP 握手）与套接字读写（等待响应）。
    # 过去只接了 connect_timeout_ms，socket_timeout_ms 声明了却零读取——
    # 运维把 ES_SOCKET_TIMEOUT_MS 调到 30000 想容忍慢查询，完全不生效。
    # AsyncElasticsearch 接受 httpx.Timeout：它把 Timeout 存进 _request_timeout，
    # 每次请求作为 perform_request(request_timeout=...) 透传给 client.request(timeout=)，
    # 优先于节点级 httpx 客户端默认值（实测确认，不是只看签名猜的）。
    connect_timeout = settings.es.connect_timeout_ms / 1000.0
    socket_timeout = settings.es.socket_timeout_ms / 1000.0
    request_timeout = httpx.Timeout(
        connect=connect_timeout,
        read=socket_timeout,
        write=socket_timeout,
        pool=connect_timeout,
    )
    # 用 httpx transport（项目已有 httpx 依赖）替代默认 aiohttp transport——
    # 修复「aiohttp 未安装导致 ES 客户端启动失败」（验证发现，生产同样会挂）
    from elastic_transport._node._http_httpx import HttpxAsyncHttpNode

    _es = AsyncElasticsearch(
        node_class=HttpxAsyncHttpNode,
        hosts=[settings.es.base_url],
        basic_auth=(settings.es.user, settings.es.password)
        if settings.es.user and settings.es.password
        else None,
        # 类型注解写的是 `DefaultType | float | None`，但运行时确实接受 httpx.Timeout：
        # 它被存进 `_request_timeout`，每次请求作为 `perform_request(request_timeout=...)`
        # 透传给 `client.request(timeout=)`（httpx 原生支持 Timeout 对象，可分别指定
        # connect/read/write/pool）。已实测确认节点收到的是完整 Timeout 而非被强转成 float。
        # 想用单条超时线只能传 float，那样 socket 与 connect 无法分开配置——正是本次要修的。
        request_timeout=request_timeout,  # type: ignore[arg-type]
        retry_on_timeout=True,
        max_retries=settings.es.max_retries,
    )
    # 验证连接
    info = await _es.info()
    logger.info("elasticsearch connected", version=info["version"]["number"])

    # 确保索引存在（含 IK 分词器）
    await _ensure_chunk_index()

    # 确保导航索引存在（幂等）
    # 注意：路由索引由 app.bootstrap.lifespan 显式调用 ensure_route_indices()，
    # 不在这里调用——否则 es 客户端会反向依赖 route_indexer，形成模块环。
    await _ensure_navigation_index()


async def close_es() -> None:
    global _es
    if _es:
        await _es.close()
        _es = None


def get_es() -> AsyncElasticsearch:
    if _es is None:
        raise RuntimeError("Elasticsearch not initialized. Call init_es() first.")
    return _es


def get_es_breaker() -> CircuitBreaker:
    return _es_breaker


def _analyzer_chain(preferred: str, search: str) -> list[tuple[str, str]]:
    """分词器降级链：配置值 → cjk 二元组 → standard。

    为什么必须经过 cjk：standard analyzer 把中文切成**单字**，关键词通道因此退化成
    "字符重叠"搜索（`match_phrase` 整句几乎不可能命中，`minimum_should_match` 被虚词
    稀释）。`cjk` 是 ES 内建 analyzer（cjk_bigram），不装 IK 插件也能拿到接近
    ik_max_word 的中文召回，是这里唯一正确的降级档位。
    """
    candidates: list[tuple[str, str]] = []
    pref = (preferred or "").strip()
    srch = (search or "").strip()
    if not pref:
        # 未配置：中文优先走 cjk，而不是把中文切单字的 standard
        candidates = [("cjk", "cjk"), ("standard", "standard")]
    elif "ik" in pref:
        candidates = [(pref, srch or pref), ("cjk", "cjk"), ("standard", "standard")]
    elif pref == "cjk":
        candidates = [("cjk", "cjk"), ("standard", "standard")]
    else:
        # 显式配置了别的 analyzer：尊重用户选择，只保留 standard 兜底
        candidates = [(pref, srch or pref), ("standard", "standard")]
    seen: set[tuple[str, str]] = set()
    chain: list[tuple[str, str]] = []
    for pair in candidates:
        if pair in seen:
            continue
        seen.add(pair)
        chain.append(pair)
    return chain


async def _analyzer_available(es: AsyncElasticsearch, analyzer: str) -> bool:
    """用 _analyze 探针确认 analyzer 真的可用（IK 插件缺失时这里会抛异常）。"""
    try:
        await es.indices.analyze(analyzer=analyzer, text="试用期")
        return True
    except Exception as e:  # 探测失败即降级，任何异常都等价
        logger.info("es analyzer unavailable", analyzer=analyzer, error=str(e))
        return False


async def _ensure_chunk_index() -> None:
    """创建文档分块索引（幂等），按 ik → cjk → standard 顺序择优。"""
    es = get_es()
    exists = await es.indices.exists(index=CHUNK_INDEX)

    for analyzer, search_analyzer in _analyzer_chain(
        settings.es.analyzer, settings.es.search_analyzer
    ):
        if not await _analyzer_available(es, analyzer):
            continue
        mapping = _build_chunk_mapping(analyzer, search_analyzer)
        if exists:
            # 允许追加新字段，如 tenantId
            try:
                await es.indices.put_mapping(index=CHUNK_INDEX, body=mapping["mappings"])
            except Exception as e:
                logger.warning(
                    "elasticsearch chunk index mapping update failed",
                    index=CHUNK_INDEX,
                    error=str(e),
                    exc_info=True,
                )
            await _warn_if_index_analyzer_mismatch(es, analyzer)
            return
        await es.indices.create(index=CHUNK_INDEX, body=mapping)
        logger.info("elasticsearch chunk index created", index=CHUNK_INDEX, analyzer=analyzer)
        return

    logger.error("no usable analyzer for chunk index", index=CHUNK_INDEX)


async def _warn_if_index_analyzer_mismatch(
    es: AsyncElasticsearch, desired: str, *, index: str = CHUNK_INDEX
) -> None:
    """索引 analyzer 无法在线修改；不一致时必须喊出来，否则关键词通道静默劣化。"""
    try:
        current = await es.indices.get_mapping(index=index)
        props = current[index]["mappings"]["properties"]
        actual = (props.get("chunkText") or {}).get("analyzer")
    except Exception:  # 只为告警，任何异常都不影响主流程
        return
    if actual and actual != desired:
        logger.warning(
            "es index analyzer mismatch (index is immutable; reindex to apply)",
            index=index,
            actual=actual,
            desired=desired,
        )


def _build_chunk_mapping(analyzer: str, search_analyzer_str: str) -> dict:
    # normalizer 与分词器无关，任何 analyzer 下都要有（docNameKeyword 写入依赖它）
    analysis: dict[str, Any] = {
        "normalizer": {"lowercase": {"type": "custom", "filter": ["lowercase"]}}
    }
    if "ik" in analyzer:
        analysis["analyzer"] = {
            "ik_smart_analyzer": {"type": "custom", "tokenizer": "ik_smart"},
            "ik_max_word_analyzer": {"type": "custom", "tokenizer": "ik_max_word"},
        }
    return {
        "settings": {"analysis": analysis},
        "mappings": {
            "dynamic": False,
            "properties": {
                "chunkId": {"type": "keyword"},
                "tenantId": {"type": "keyword"},
                "documentId": {"type": "long"},
                "taskId": {"type": "long"},
                "chunkNo": {"type": "integer"},
                "documentName": {
                    "type": "text",
                    "analyzer": analyzer,
                    "search_analyzer": search_analyzer_str,
                },
                "sectionPath": {
                    "type": "text",
                    "analyzer": analyzer,
                    "search_analyzer": search_analyzer_str,
                },
                "structureNodeId": {"type": "long"},
                "structureNodeType": {"type": "integer"},
                "canonicalPath": {"type": "keyword"},
                "itemIndex": {"type": "integer"},
                "knowledgeScopeCode": {"type": "keyword"},
                "knowledgeScopeName": {
                    "type": "text",
                    "analyzer": analyzer,
                    "search_analyzer": search_analyzer_str,
                },
                "businessCategory": {"type": "keyword"},
                "documentTags": {"type": "keyword"},
                # 派生精确字段（索引时由 enrich_chunk_document 回填）：
                # 编号类值是闭集，必须 keyword + term 查询，不能交给分词器。
                "clauseNumber": {"type": "keyword"},
                "subClauseNumbers": {"type": "keyword"},
                "docNameKeyword": {"type": "keyword", "normalizer": "lowercase"},
                "gradeCodes": {"type": "keyword"},
                "cityClasses": {"type": "keyword"},
                "chunkText": {
                    "type": "text",
                    "analyzer": analyzer,
                    "search_analyzer": search_analyzer_str,
                },
            },
        },
    }


# B1-4：读 ES_NAVIGATION_INDEX_NAME（默认 {index_prefix}_navigation_index）
NAVIGATION_INDEX = settings.es.navigation_index_name


async def _ensure_navigation_index() -> None:
    """创建文档章节导航索引（幂等），按 ik → cjk → standard 顺序择优。"""
    es = get_es()
    exists = await es.indices.exists(index=NAVIGATION_INDEX)

    for analyzer, search_analyzer in _analyzer_chain(
        settings.es.analyzer, settings.es.search_analyzer
    ):
        if not await _analyzer_available(es, analyzer):
            continue
        mapping = _build_navigation_mapping(analyzer, search_analyzer)
        if exists:
            try:
                await es.indices.put_mapping(index=NAVIGATION_INDEX, body=mapping["mappings"])
            except Exception as e:
                logger.warning(
                    "elasticsearch navigation index mapping update failed",
                    index=NAVIGATION_INDEX,
                    error=str(e),
                    exc_info=True,
                )
            await _warn_if_index_analyzer_mismatch(es, analyzer, index=NAVIGATION_INDEX)
            return
        await es.indices.create(index=NAVIGATION_INDEX, body=mapping)
        logger.info(
            "elasticsearch navigation index created",
            index=NAVIGATION_INDEX,
            analyzer=analyzer,
        )
        return

    logger.error("no usable analyzer for navigation index", index=NAVIGATION_INDEX)


def _build_navigation_mapping(analyzer: str, search_analyzer_str: str) -> dict:
    return {
        "settings": {
            "analysis": {
                "analyzer": {
                    "ik_smart_analyzer": {"type": "custom", "tokenizer": "ik_smart"},
                    "ik_max_word_analyzer": {"type": "custom", "tokenizer": "ik_max_word"},
                }
            }
        }
        if "ik" in analyzer
        else {},
        "mappings": {
            "dynamic": False,
            "properties": {
                "nodeId": {"type": "long"},
                "tenantId": {"type": "keyword"},
                "documentId": {"type": "long"},
                "parseTaskId": {"type": "long"},
                "nodeType": {"type": "keyword"},
                "nodeCode": {"type": "keyword"},
                "nodeNo": {"type": "integer"},
                "depth": {"type": "integer"},
                "parentNodeId": {"type": "long"},
                "title": {
                    "type": "text",
                    "analyzer": analyzer,
                    "search_analyzer": search_analyzer_str,
                },
                "anchorText": {
                    "type": "text",
                    "analyzer": analyzer,
                    "search_analyzer": search_analyzer_str,
                },
                "sectionPath": {
                    "type": "text",
                    "analyzer": analyzer,
                    "search_analyzer": search_analyzer_str,
                },
                "canonicalPath": {"type": "keyword"},
                "contentText": {
                    "type": "text",
                    "analyzer": analyzer,
                    "search_analyzer": search_analyzer_str,
                },
                "itemIndex": {"type": "integer"},
            },
        },
    }
