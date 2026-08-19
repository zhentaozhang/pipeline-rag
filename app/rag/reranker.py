"""
Rerank 精排客户端（SiliconFlow BGE-reranker-v2-m3 兼容协议）
"""

import asyncio
import hashlib
import threading
import time

import httpx
import structlog

from app.common.lru import LRUCache
from app.config import get_settings
from app.config.access import cfg
from app.contracts import Evidence

logger = structlog.get_logger(__name__)
settings = get_settings()

_rerank_client: httpx.AsyncClient | None = None
_rerank_client_lock = threading.Lock()

# 响应缓存：相同 (model, query, documents) 的重排请求直接复用分数，省一次 API 调用。
# key = sha256(序列化)，value = results。进程内缓存，跨 worker 不共享。
# 用 LRUCache 而非裸 dict：旧实现淘汰时取 `next(iter(dict))`（插入序 = FIFO），
# 热条目会被冷条目挤掉，命中率随语料增长而下降，注释却写着 LRU。
_rerank_cache: LRUCache[str, list[dict]] = LRUCache(maxsize=512)


def _rerank_cache_key(model: str, query: str, docs: list[str]) -> str:
    payload = "\x1f".join([model, query, *docs])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _get_rerank_client() -> httpx.AsyncClient:
    """模块级单例 httpx 客户端（避免每次 rerank 创建新连接池）"""
    global _rerank_client
    if _rerank_client is None:
        with _rerank_client_lock:
            if _rerank_client is None:
                connect_timeout = settings.rerank.connect_timeout_ms / 1000.0
                read_timeout = settings.rerank.read_timeout_ms / 1000.0
                _rerank_client = httpx.AsyncClient(
                    timeout=httpx.Timeout(
                        connect_timeout, read=read_timeout, write=read_timeout, pool=connect_timeout
                    )
                )
    return _rerank_client


async def close_rerank_client() -> None:
    """关闭模块级 httpx 客户端（lifespan shutdown 调用）。

    旧实现只创建不关闭：进程退出时靠 GC 收尾，而 uvicorn 优雅关闭期间
    GC 未必跑，连接会留在 TIME_WAIT/ESTABLISHED 直到内核超时；
    在测试里则表现为 "Unclosed client session" 告警。
    """
    global _rerank_client
    client = _rerank_client
    _rerank_client = None
    if client is not None:
        try:
            await client.aclose()
        except Exception:
            logger.warning("rerank client close failed", exc_info=True)


class Reranker:
    """
    调用外部 Rerank API 对候选证据重新排序。
    SiliconFlow 兼容 OpenAI Reranking 协议。
    """

    async def rerank(self, query: str, evidences: list[Evidence]) -> list[Evidence]:
        """
        调用硅基流动（SiliconFlow）Reranker 接口，
        计算 query 与多段证据的相关性得分并重排。
        """
        if not settings.rerank.enabled or not evidences:
            return evidences

        logger.debug("reranking", count=len(evidences), query=query[:50])

        url = f"{settings.rerank.base_url.rstrip('/')}/rerank"
        headers = {
            "Authorization": f"Bearer {settings.rerank.api_key}",
            "Content-Type": "application/json",
        }

        # 送打分条数上限（score_cap，0=全部）：超出部分不送 API，但不得丢弃，
        # 追加在已评分结果之后（无分数），由下游按原有融合分兜底。
        cap = int(cfg(settings, "rerank", "score_cap") or 0)
        head = evidences[:cap] if 0 < cap < len(evidences) else evidences
        tail = evidences[len(head) :]

        if cfg(settings, "rerank", "inject_title_breadcrumbs"):
            docs_to_rerank = [
                f"【{ev.title}】\n{ev.content}"
                if ev.title and ev.title != "未知文档片段"
                else ev.content
                for ev in head
            ]
        else:
            docs_to_rerank = [ev.content for ev in head]
        payload = {
            "model": settings.rerank.model,
            "query": query,
            "documents": docs_to_rerank,
            "return_documents": False,
            # 让 API 返回全部候选的分数：截断留到下游（父块提升后再按 final_top_k 收口），
            # 否则候选在进入提升前就被砍掉，父块多样性直接受损。
            "top_n": len(docs_to_rerank),
        }

        try:
            # monotonic：墙钟回拨会让 duration_ms 变负，污染慢查询统计
            start_ts = time.monotonic()

            # 响应缓存：相同重排请求直接复用分数，省一次 API 调用。
            # 命中时 duration_ms=0（未真正调 API），下游据此可区分"缓存命中"与"真实耗时"。
            cache_key = _rerank_cache_key(settings.rerank.model, query, docs_to_rerank)
            cache_ttl = float(cfg(settings, "rerank", "cache_ttl_seconds") or 0)
            # TTL 可运行时调整：按当前配置刷新缓存实例的 ttl（0 = 关闭缓存）
            _rerank_cache.ttl = cache_ttl if cache_ttl > 0 else None
            results: list[dict] | None = _rerank_cache.get(cache_key) if cache_ttl > 0 else None

            if results is None:
                client = _get_rerank_client()
                resp = await client.post(url, headers=headers, json=payload)
                resp.raise_for_status()
                data = resp.json()
                results = data.get("results", [])
                # results format: [{"index": 0, "relevance_score": 0.8}, ...]
                if cache_ttl > 0:
                    _rerank_cache.set(cache_key, results)
                duration_ms = int((time.monotonic() - start_ts) * 1000)
            else:
                logger.debug("rerank cache hit", query=query[:50], count=len(results))
                duration_ms = 0

            # sort by relevance_score DESC, then limit to topN
            results_sorted = sorted(
                results,
                key=lambda r: -(float(r.get("relevance_score", 0))),
            )
            # 本地保留条数只看 keep_top_n（0 = 不截断）。
            # 旧配置项 top_n 只用于 API 侧"送打分条数"，不再兼任本地截断开关，
            # 否则 50 个候选重排完只留 10 个孩子进父块提升，且无任何日志。
            keep_top_n = int(cfg(settings, "rerank", "keep_top_n") or 0)
            if keep_top_n > 0:
                # keep_top_n 是"最终保留条数"硬上限：此时未送打分的尾巴也不再追加。
                results_sorted = results_sorted[:keep_top_n]
                tail = []

            reranked = []
            for item in results_sorted:
                idx = item.get("index")
                if idx is not None and 0 <= idx < len(head):
                    ev = head[idx].model_copy()
                    relevance_score = float(item.get("relevance_score", 0.0))
                    ev.rerank_score = relevance_score
                    ev.rerank_model = settings.rerank.model
                    ev.rerank_query = query
                    ev.rerank_duration_ms = duration_ms
                    ev.rerank_original_index = idx
                    reranked.append(ev)

            return reranked + [e.model_copy() for e in tail]

        except (Exception, asyncio.CancelledError):
            logger.exception("rerank failed, propagating to sub-question exception handler")
            raise
