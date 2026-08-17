"""
向量检索通道（PGVector）

使用 asyncpg 直接查询 pipeline_rag_document_embedding 表，
基于 cosine similarity 过滤并排序。
"""

import asyncio
import threading
from typing import Any

import structlog

from app.common.lru import LRUCache
from app.common.utils import safe_int
from app.config import get_settings
from app.config.access import cfg
from app.contracts import Evidence, SubQuestion
from app.infra.embedding import get_embedding_provider
from app.rag.evidence_meta import leaf_section_title

logger = structlog.get_logger(__name__)
settings = get_settings()

# 候选多样性：同一父块最多保留 3 条。向量 top-k 常被同一父块的近似重复子块占满，
# 而父块提升只合并、不补位——配额必须在提升之前做，事后去重补不回被挤掉的章节。
_MAX_PER_PARENT = 3
_DIVERSITY_OVERFETCH = 2


def _format_embedding(embedding: list[float]) -> str:
    """把查询向量序列化为 pgvector 文本格式（float32 精度）。

    OpenAI 系 embedding 输出本身就是 float32 精度，而 ``str(float)`` 默认输出
    ~17 位有效数字，把 float32 无法表达的尾数也一并打印出来（如
    ``0.9044106320002978``），1536 维向量约 30KB 文本。改用 ``.7g``（float32
    的 7 位有效数字）后体积约减半、序列化更快，且不损失模型真实精度；科学计数法
    （如 ``1e-07``）pgvector 同样能解析。保留 ``0.1`` 这类短尾数不变成 ``0.1000000``。
    """
    return "[" + ",".join(format(float(v), ".7g") for v in embedding) + "]"


# 进程内查询向量缓存：
# - LRU：超出 512 条淘汰最久未使用项（LRUCache 维护真实访问序）；
# - TTL：RAG_EMBEDDING_CACHE_TTL_SECONDS 秒后失效（<=0 = 永不过期，仅按容量淘汰）；
# - single-flight：并发相同 query 只发一次 embedding 请求，其余 await 同一 future。
# 注意仍是进程内缓存：跨 worker/进程不共享，重复查询仍会重复计算。
_EMBED_CACHE: LRUCache[str, list[float]] = LRUCache(maxsize=512)
_EMBED_CACHE_LOCK = threading.Lock()  # 保护 _inflight（LRUCache 自带线程锁）
_inflight: dict[str, asyncio.Future[list[float]]] = {}


def _embed_cache_ttl_seconds() -> float:
    rag = getattr(settings, "rag", None)
    return float(getattr(rag, "embedding_cache_ttl_seconds", 3600) or 0)


class VectorRetrievalChannel:
    """
    PGVector 语义检索通道。
    先用 OpenAI embedding 将查询向量化，再做 cosine similarity 查询。
    """

    def __init__(self) -> None:
        # 走 app.infra.embedding 的抽象（而非直连 embedding client）：
        # 熔断、维度自检、provider 切换都在那一层，直连会绕过它们。
        self._provider = get_embedding_provider()
        # 内部吞掉的异常写在这里：引擎据此把"故障"与"真的空"区分开
        self.last_error = ""

    async def _embed(self, text: str) -> list[float]:
        """调用 Embedding API 获取查询向量（带 TTL + LRU 缓存 + single-flight 去重）"""
        # 键里必须带模型：换 embedding 模型后旧向量不可复用
        cache_key = f"{settings.llm.embedding_model}:{text.strip()}"
        ttl = _embed_cache_ttl_seconds()
        # TTL 允许运行时按配置调整（<=0 表示永不过期，只按容量淘汰）
        _EMBED_CACHE.ttl = ttl if ttl > 0 else None

        cached = _EMBED_CACHE.get(cache_key)
        if cached is not None:
            return cached

        # single-flight：并发相同 query 只发一次请求。
        # 关键：绝不能在持锁状态下 await —— 否则等待方持锁阻塞 set_result 方拿锁写缓存，死锁。
        loop = asyncio.get_running_loop()
        with _EMBED_CACHE_LOCK:
            fut = _inflight.get(cache_key)
            if fut is not None and not fut.done():
                pending: asyncio.Future[list[float]] | None = fut
            else:
                fut = loop.create_future()
                _inflight[cache_key] = fut
                pending = None
        if pending is not None:
            return await pending

        try:
            vectors = await self._provider.embed_batch([text])
            if not vectors:
                raise RuntimeError("embedding provider returned no vector")
            vec = vectors[0]
            _EMBED_CACHE.set(cache_key, vec)
            if not fut.done():
                fut.set_result(vec)
            return vec
        except BaseException as e:
            if not fut.done():
                fut.set_exception(e)
            raise
        finally:
            with _EMBED_CACHE_LOCK:
                _inflight.pop(cache_key, None)

    @staticmethod
    def _build_sql(
        sub_q: SubQuestion,
        embedding_str: str,
        limit: int,
        *,
        role: str | None = "child",
    ) -> tuple[str, list]:
        sql = """
            SELECT id AS chunk_id, 
                   document_id, 
                   parent_block_id,
                   section_path, 
                   chunk_text AS content,
                   chunk_role,
                   metadata_json->>'documentName' AS document_name,
                   1 - (embedding <=> $1::vector) AS similarity
            FROM pipeline_rag_document_embedding
            WHERE 1=1
        """

        # args 混装 str / int / list，显式标注为 list[Any]
        args: list[Any] = [embedding_str]
        param_idx = 2

        # 租户过滤必须 fail-closed：tenant_id 缺失/空白时收敛到 default，
        # 绝不允许退化为跨租户全表检索。
        # 角色过滤用字面量：值域只有 child/parent，不接受外部输入。
        if role == "child":
            sql += " AND chunk_role = 'child'"
        elif role == "parent":
            sql += " AND chunk_role = 'parent'"

        tenant_id = (sub_q.tenant_id or "").strip() or "default"
        sql += f" AND tenant_id = ${param_idx}"
        args.append(tenant_id)
        param_idx += 1

        if sub_q.scope_code:
            sql += f" AND metadata_json->>'scope_code' = ${param_idx}"
            args.append(sub_q.scope_code)
            param_idx += 1

        if sub_q.doc_ids:
            doc_id_ints = [d for d in (safe_int(x) for x in sub_q.doc_ids) if d != 0]
            if doc_id_ints:
                sql += f" AND document_id = ANY(${param_idx}::bigint[])"
                args.append(doc_id_ints)
                param_idx += 1

        if sub_q.structure_node_id is not None:
            sql += f" AND structure_node_id = ${param_idx}"
            args.append(sub_q.structure_node_id)
            param_idx += 1

        if sub_q.section_path:
            sql += f" AND section_path LIKE ${param_idx}"
            args.append(sub_q.section_path + "%")
            param_idx += 1

        if sub_q.canonical_path:
            sql += f" AND canonical_path LIKE ${param_idx}"
            args.append(sub_q.canonical_path + "%")
            param_idx += 1

        if sub_q.item_index is not None:
            sql += f" AND item_index = ${param_idx}"
            args.append(sub_q.item_index)
            param_idx += 1

        # 文档生命周期与类型下推过滤：status_filter 显式指定时优先；
        # 否则 include_deprecated is not True（None/False）时只看现行有效文档。
        # 统一判据：None 与 False 等价（默认仅召回 active），仅 True 放行作废文档。
        if getattr(sub_q, "status_filter", None):
            sql += f" AND metadata_json->>'status' = ${param_idx}"
            args.append(sub_q.status_filter)
            param_idx += 1
        elif getattr(sub_q, "include_deprecated", None) is not True:
            sql += " AND COALESCE(metadata_json->>'status', 'active') = 'active'"

        if getattr(sub_q, "doc_type", None):
            sql += f" AND metadata_json->>'doc_type' = ${param_idx}"
            args.append(sub_q.doc_type)
            param_idx += 1

        if sub_q.document_name_hints:
            placeholders = ", ".join(
                f"${param_idx + i}" for i in range(len(sub_q.document_name_hints))
            )
            sql += f" AND metadata_json->>'documentName' ILIKE ANY(ARRAY[{placeholders}])"
            args.extend(f"%{h}%" for h in sub_q.document_name_hints)
            param_idx += len(sub_q.document_name_hints)

        if sub_q.business_category_hints:
            placeholders = ", ".join(
                f"${param_idx + i}" for i in range(len(sub_q.business_category_hints))
            )
            sql += f" AND metadata_json->>'businessCategory' = ANY(ARRAY[{placeholders}])"
            args.extend(sub_q.business_category_hints)
            param_idx += len(sub_q.business_category_hints)

        if sub_q.document_tag_hints:
            placeholders = ", ".join(
                f"${param_idx + i}" for i in range(len(sub_q.document_tag_hints))
            )
            sql += f" AND COALESCE(string_to_array(metadata_json->>'documentTags', ','), ARRAY[]::text[]) && ARRAY[{placeholders}]"
            args.extend(sub_q.document_tag_hints)
            param_idx += len(sub_q.document_tag_hints)

        sql += f" ORDER BY embedding <=> $1::vector ASC LIMIT ${param_idx}"
        args.append(limit)

        return sql, args

    @staticmethod
    def _apply_diversity(
        rows: list[Any],
        limit: int,
        max_per_parent: int,
        max_per_doc: int,
        max_parents: int = 0,
    ) -> list[Any]:
        """按父块/文档配额裁剪候选，把位置让给不同章节。

        向量 top-k 常被同一父块的近似重复子块占满，而父块提升只合并、不补位——
        多样性必须做在提升**之前**。配额按距离升序消费，保留下来的仍是最相近的候选。
        """
        if max_per_parent <= 0 and max_per_doc <= 0:
            return rows

        kept: list[Any] = []
        per_parent: dict[Any, int] = {}
        per_doc: dict[Any, int] = {}
        parent_hits = 0
        for row in rows:
            parent_id = row.get("parent_block_id")
            doc_id = row.get("document_id")
            if row.get("chunk_role") == "parent":
                if max_parents > 0 and parent_hits >= max_parents:
                    continue
                parent_hits += 1
            if (
                max_per_parent > 0
                and parent_id is not None
                and per_parent.get(parent_id, 0) >= max_per_parent
            ):
                continue
            if max_per_doc > 0 and doc_id is not None and per_doc.get(doc_id, 0) >= max_per_doc:
                continue
            kept.append(row)
            if parent_id is not None:
                per_parent[parent_id] = per_parent.get(parent_id, 0) + 1
            if doc_id is not None:
                per_doc[doc_id] = per_doc.get(doc_id, 0) + 1
            if len(kept) >= limit:
                break
        return kept

    async def retrieve(self, sub_q: SubQuestion) -> list[Evidence]:
        """
        向量相似度检索。
        """

        logger.debug("vector channel query", sub_q=sub_q.text[:50])

        # 0. 查询归一化：只剥离客套前缀与统一数字写法，不做同义替换
        #    （替换会改变语义位置，破坏"按原话召回"）。
        from app.rag.query_canonical import canonicalize_query

        query_text = canonicalize_query(sub_q.text)

        # 1. 向量化查询
        try:
            query_embedding = await self._embed(query_text)
        except Exception as e:
            self.last_error = f"embed failed: {e}"
            logger.error("failed to embed query", error=str(e), exc_info=True)
            return []

        # 2. 序列化 embedding 为 pgvector 格式（float32 精度，见 _format_embedding）
        embedding_str = _format_embedding(query_embedding)

        # 3. 构建 SQL：先过采样，再按父块配额裁剪回 limit
        top_k = settings.rag.vector_top_k
        max_k = cfg(settings, "rag", "max_channel_top_k") or 50
        limit = 10 if top_k <= 0 else min(top_k, max_k)

        # 精确标识型靠小块精确命中；概念/多条件型额外引入父块（小节级）语义入口。
        from app.rag.query_profile import build_query_profile

        profile = build_query_profile(query_text)
        role = "child" if profile.kind == "exact_id" else None
        max_parents = 0 if role else max(1, limit // 3)

        sql, args = self._build_sql(sub_q, embedding_str, limit * _DIVERSITY_OVERFETCH, role=role)

        from app.infra.pg import fetch as _pg_fetch

        evidences: list[Evidence] = []

        try:
            rows = await _pg_fetch(sql, *args)
        except Exception as e:
            self.last_error = f"pgvector query failed: {e}"
            logger.error("pgvector query failed", error=str(e), exc_info=True)
            return evidences

        # 配额裁剪：过采样后按父块去重，最终不超过 limit 条
        rows = self._apply_diversity(rows, limit, _MAX_PER_PARENT, 0, max_parents)

        for row in rows:
            section_path = row["section_path"] or ""
            document_name = row.get("document_name") or ""
            evidences.append(
                Evidence(
                    chunk_id=str(row["chunk_id"]),
                    content=row["content"],
                    title=section_path or document_name or "未知文档片段",
                    source_type="document",
                    score=float(row["similarity"]),
                    original_score=float(row["similarity"]),
                    channel="vector",
                    doc_id=str(row["document_id"]),
                    document_name=document_name,
                    section_path=section_path,
                    section_title=leaf_section_title(section_path),
                )
            )

        return evidences
