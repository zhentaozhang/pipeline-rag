"""PostgreSQL/pgvector 连接池、建表与向量维度自检。"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import asyncpg
import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import get_settings
from app.infra.circuit_breaker import CircuitBreakerConfig, CircuitBreakerRegistry

logger = structlog.get_logger(__name__)

settings = get_settings()

_EMBEDDING_TABLE = "public.pipeline_rag_document_embedding"

_pool: asyncpg.Pool | None = None
_engine = None
async_session_maker: async_sessionmaker[AsyncSession] | None = None
_pool_lock: asyncio.Lock | None = None
_pg_breaker = CircuitBreakerRegistry.get_or_register(
    "pg",
    CircuitBreakerConfig(
        name="pg",
        failure_threshold=settings.circuit_breaker.llm_failure_threshold,
        recovery_timeout=settings.circuit_breaker.llm_recovery_timeout,
        timeout=settings.circuit_breaker.default_timeout,
    ),
)


def _get_pool_lock() -> asyncio.Lock:
    global _pool_lock
    if _pool_lock is None:
        _pool_lock = asyncio.Lock()
    return _pool_lock


async def init_pg() -> None:
    global _pool, _engine, async_session_maker
    if _pool is not None:
        return  # 已初始化，避免泄漏旧连接池

    async def _init_pg_connection(conn: asyncpg.Connection) -> None:
        await _exec_optional(
            conn, "SET hnsw.iterative_scan = 'relaxed'", reason="hnsw_iterative_scan"
        )
        await _exec_optional(conn, "SET hnsw.ef_search = 100", reason="hnsw_ef_search")

    async with _get_pool_lock():
        if _pool is not None:
            return
        _pool = await asyncpg.create_pool(
            user=settings.postgres.user,
            password=settings.postgres.password,
            database=settings.postgres.db,
            host=settings.postgres.host,
            port=settings.postgres.port,
            min_size=settings.postgres.asyncpg_min_size,
            max_size=settings.postgres.asyncpg_max_size,
            init=_init_pg_connection,
        )
        _engine = create_async_engine(
            settings.postgres.url,
            pool_size=settings.postgres.sqlalchemy_pool_size,
            max_overflow=settings.postgres.sqlalchemy_max_overflow,
            pool_pre_ping=True,
        )
        async_session_maker = async_sessionmaker(
            bind=_engine,
            class_=AsyncSession,
            expire_on_commit=False,
        )
        # 确保 PGVector 所需的表存在
        await _ensure_pg_tables()
        # 只读体检：配置维度 vs 列维度（不阻断启动，只留痕）
        await _run_startup_checks()


async def _exec_optional(conn: asyncpg.Connection, sql: str, *, reason: str) -> bool:
    """可选 DDL：失败不阻断启动，但必须留痕。

    历史实现用 contextlib.suppress 吞掉所有 DDL 异常，索引没建、扩展没装都不可见，
    只会在线上以"检索变慢"或"查不到"的形式暴露。
    """
    try:
        await conn.execute(sql)
        return True
    except Exception as exc:
        logger.warning("optional schema step skipped", reason=reason, error=str(exc)[:300])
        return False


async def _ensure_pg_tables() -> None:
    """建表与索引。

    分两类：
    - 必须成功（扩展 / 表 / 租户列 / upsert 唯一索引 / HNSW）：失败直接抛出，
      让启动暴露问题，而不是留到第一次查询。
    - 可选增强（普通索引 / JSONB 表达式索引 / trgm）：失败降级，但必须留痕。
    """
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        await conn.execute("CREATE EXTENSION IF NOT EXISTS vector")

        _embed_dim = getattr(settings.llm, "embedding_dimensions", 1536) or 1536

        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS public.document_chunk (
                chunk_id VARCHAR(64) NOT NULL,
                tenant_id VARCHAR(64) DEFAULT 'default' NOT NULL,
                doc_id VARCHAR(64) NOT NULL,
                parent_chunk_id VARCHAR(64),
                chunk_index INTEGER NOT NULL DEFAULT 0,
                content TEXT NOT NULL,
                chunk_type VARCHAR(32) NOT NULL DEFAULT 'child',
                token_count INTEGER DEFAULT 0,
                section_title VARCHAR(512),
                PRIMARY KEY (chunk_id)
            )
        """
        )
        await conn.execute(
            "ALTER TABLE public.document_chunk ADD COLUMN IF NOT EXISTS tenant_id VARCHAR(64) DEFAULT 'default' NOT NULL"
        )
        for idx_col in ("doc_id", "tenant_id"):
            await _exec_optional(
                conn,
                f"CREATE INDEX IF NOT EXISTS idx_document_chunk_{idx_col} ON public.document_chunk ({idx_col})",
                reason=f"document_chunk_index_{idx_col}",
            )

        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS public.pipeline_rag_document_embedding (
                id BIGINT NOT NULL,
                tenant_id VARCHAR(64) DEFAULT 'default' NOT NULL,
                document_id BIGINT NOT NULL,
                task_id BIGINT NOT NULL,
                plan_id BIGINT,
                parent_block_id BIGINT NOT NULL,
                chunk_no INTEGER NOT NULL,
                source_type SMALLINT DEFAULT 1,
                section_path VARCHAR(1000),
                structure_node_id BIGINT,
                structure_node_type SMALLINT,
                canonical_path VARCHAR(1000),
                item_index INTEGER,
                chunk_text TEXT NOT NULL,
                chunk_role VARCHAR(16) DEFAULT 'child' NOT NULL,
                char_count INTEGER DEFAULT 0,
                token_count INTEGER DEFAULT 0,
                embedding_model VARCHAR(128),
                metadata_json JSONB DEFAULT '{}'::jsonb,
                embedding VECTOR(__EMB_DIM__) NOT NULL,
                create_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                edit_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                status SMALLINT DEFAULT 1,
                PRIMARY KEY (id)
            )
            """.replace("__EMB_DIM__", str(_embed_dim))
        )
        await conn.execute(
            "ALTER TABLE public.pipeline_rag_document_embedding ADD COLUMN IF NOT EXISTS tenant_id VARCHAR(64) DEFAULT 'default' NOT NULL"
        )
        await conn.execute(
            "ALTER TABLE public.pipeline_rag_document_embedding ADD COLUMN IF NOT EXISTS chunk_role VARCHAR(16) DEFAULT 'child' NOT NULL"
        )

        for idx_col in (
            "tenant_id",
            "document_id",
            "task_id",
            "plan_id",
            "parent_block_id",
            "status",
        ):
            await _exec_optional(
                conn,
                f"CREATE INDEX IF NOT EXISTS idx_embedding_{idx_col} ON public.pipeline_rag_document_embedding ({idx_col})",
                reason=f"embedding_index_{idx_col}",
            )

        # vectorizer.py 使用 ON CONFLICT (document_id, chunk_no) DO UPDATE 做 UPSERT，
        # PostgreSQL 要求冲突目标必须匹配唯一索引，否则执行期报 42P10（历史 Bug A1）。
        # 父块与子块的 chunk_no 各自从 0 编号，唯一键必须带 chunk_role，否则同号冲突。
        await conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uk_embedding_document_chunk_role "
            "ON public.pipeline_rag_document_embedding (document_id, chunk_role, chunk_no)"
        )
        # 旧的 (document_id, chunk_no) 唯一索引会被 parent/child 同号数据撞坏，必须移除。
        await conn.execute("DROP INDEX IF EXISTS uk_embedding_document_chunk")
        await _exec_optional(
            conn,
            "CREATE INDEX IF NOT EXISTS idx_embedding_tenant_doc "
            "ON public.pipeline_rag_document_embedding (tenant_id, document_id)",
            reason="embedding_tenant_doc_index",
        )

        # 用户事实记忆（账本式）：表没有 ORM 模型，读写全在 app/memory/facts.py 的裸
        # SQL 里，所以和 document_chunk 一样必须在启动期建。alembic 0007 只在 PG 上补
        # 时态列（MySQL 上整条跳过），干净库的建表以这里为准。
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS public.user_fact_memory (
                id BIGINT PRIMARY KEY,
                conversation_id VARCHAR(64) NOT NULL,
                user_key VARCHAR(64),
                content TEXT NOT NULL,
                category VARCHAR(32) NOT NULL DEFAULT 'fact',
                -- 与 0007 迁移一致：不给维度。事实表走的是少量行的距离扫描，
                -- 没有 HNSW 索引，钉死维度只会让换 embedding 模型变成一次 DDL 事故。
                embedding VECTOR NOT NULL,
                source_exchange_id BIGINT,
                source TEXT NOT NULL DEFAULT 'model_inferred',
                valid_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                invalid_at TIMESTAMPTZ,
                create_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                edit_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        # 升级路径：表已存在时补上阶段 2 新增的三列（幂等）。
        await conn.execute(
            "ALTER TABLE public.user_fact_memory "
            "ADD COLUMN IF NOT EXISTS source TEXT NOT NULL DEFAULT 'model_inferred'"
        )
        await conn.execute(
            "ALTER TABLE public.user_fact_memory "
            "ADD COLUMN IF NOT EXISTS valid_at TIMESTAMPTZ NOT NULL DEFAULT now()"
        )
        await conn.execute(
            "ALTER TABLE public.user_fact_memory ADD COLUMN IF NOT EXISTS invalid_at TIMESTAMPTZ"
        )
        # 回填：历史行一律视为「自创建以来一直成立」，与 0007 迁移同一口径。
        await _exec_optional(
            conn,
            "UPDATE public.user_fact_memory "
            "SET valid_at = COALESCE(create_time, now())::timestamptz "
            "WHERE valid_at > now()",
            reason="user_fact_valid_at_backfill",
        )
        # 检索只在有效行上做向量距离比较；索引覆盖 (conversation_id, invalid_at) 过滤。
        await _exec_optional(
            conn,
            "CREATE INDEX IF NOT EXISTS ix_user_fact_valid "
            "ON public.user_fact_memory (conversation_id, invalid_at)",
            reason="user_fact_valid_index",
        )

        # HNSW 向量索引：没有它 embedding <=> $1 退化为全表扫描，属于性能正确性的一部分。
        # 旧表 embedding 列可能为无维度 VECTOR，HNSW 要求固定维度 → 幂等 ALTER。
        if settings.postgres.hnsw_index_enabled:
            _emb_dim = getattr(settings.llm, "embedding_dimensions", 1536) or 1536
            try:
                await conn.execute(
                    f"ALTER TABLE {_EMBEDDING_TABLE} ALTER COLUMN embedding TYPE VECTOR({_emb_dim})"
                )
            except Exception as exc:
                logger.warning(
                    "embedding column dimension alter skipped",
                    table=_EMBEDDING_TABLE,
                    expected=_emb_dim,
                    error=str(exc)[:300],
                    hint="表内已有向量时 pgvector 无法改变维度；如需换模型请重建列并重算向量",
                )
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_embedding_hnsw "
                "ON public.pipeline_rag_document_embedding "
                "USING hnsw (embedding vector_cosine_ops)"
            )

        # JSONB 元数据过滤表达式索引：纯性能增强，失败只降级留痕。
        if settings.postgres.jsonb_index_enabled:
            await _exec_optional(
                conn, "CREATE EXTENSION IF NOT EXISTS pg_trgm", reason="pg_trgm_extension"
            )
            for json_col, index_name in (
                ("scope_code", "idx_embedding_meta_scope"),
                ("status", "idx_embedding_meta_status"),
                ("doc_type", "idx_embedding_meta_doc_type"),
                ("businessCategory", "idx_embedding_meta_business_category"),
            ):
                await _exec_optional(
                    conn,
                    f"CREATE INDEX IF NOT EXISTS {index_name} "
                    f"ON {_EMBEDDING_TABLE} ((metadata_json->>'{json_col}'))",
                    reason=f"jsonb_index_{json_col}",
                )
            await _exec_optional(
                conn,
                "CREATE INDEX IF NOT EXISTS idx_embedding_meta_docname_trgm "
                "ON public.pipeline_rag_document_embedding "
                "USING gin (metadata_json->>'documentName' gin_trgm_ops)",
                reason="jsonb_index_document_name_trgm",
            )


class EmbeddingDimensionReport:
    """embedding 列维度体检结果（只读，不修改 schema）。"""

    __slots__ = ("actual", "detail", "expected", "status")

    def __init__(
        self,
        *,
        expected: int | None,
        actual: int | None,
        status: str,
        detail: str = "",
    ) -> None:
        self.expected = expected
        self.actual = actual
        self.status = status
        self.detail = detail

    def __repr__(self) -> str:  # pragma: no cover - 仅调试用
        return (
            f"EmbeddingDimensionReport(expected={self.expected}, actual={self.actual}, "
            f"status={self.status!r}, detail={self.detail!r})"
        )


async def probe_embedding_dimension(
    *, expected: int | None = None, pool: asyncpg.Pool | None = None
) -> EmbeddingDimensionReport:
    """比对配置维度与 pgvector 列的实际维度（atttypmod）。

    status 取值：ok / mismatch / untyped / unknown / skipped。
    任何异常都降级为 unknown —— 启动期体检不能因为监控自身把服务拖挂。
    """
    _expected = settings.llm.embedding_dimensions if expected is None else expected
    if not _expected or _expected <= 0:
        return EmbeddingDimensionReport(
            expected=_expected, actual=None, status="skipped", detail="configured dimension not set"
        )

    try:
        target_pool = pool if pool is not None else get_pg_pool()
        async with target_pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT a.atttypmod AS atttypmod
                FROM pg_attribute a
                WHERE a.attrelid = $1::regclass
                  AND a.attname = 'embedding'
                  AND a.attnum > 0
                  AND NOT a.attisdropped
                """,
                _EMBEDDING_TABLE,
            )
    except Exception as exc:
        logger.warning("embedding dimension probe failed", error=str(exc)[:300])
        return EmbeddingDimensionReport(
            expected=_expected, actual=None, status="unknown", detail=str(exc)[:300]
        )

    typmod = int(row["atttypmod"]) if row is not None else None
    if typmod is None:
        return EmbeddingDimensionReport(
            expected=_expected,
            actual=None,
            status="unknown",
            detail="embedding column not found",
        )
    if typmod <= 0:
        logger.warning(
            "embedding column has no fixed dimension",
            table=_EMBEDDING_TABLE,
            expected=_expected,
            hint="无固定维度的 VECTOR 列无法建 HNSW 索引，向量检索会退化为全表扫描",
        )
        return EmbeddingDimensionReport(expected=_expected, actual=None, status="untyped")

    if typmod != _expected:
        logger.warning(
            "embedding dimension mismatch between config and pgvector column",
            table=_EMBEDDING_TABLE,
            expected=_expected,
            actual=typmod,
            hint="LLM_EMBEDDING_DIMENSIONS 与列维度不一致：入库/检索会报 "
            "expected N dimensions；换模型需重建列并重算全部向量",
        )
        return EmbeddingDimensionReport(expected=_expected, actual=typmod, status="mismatch")

    logger.info("embedding dimension consistent", dimensions=typmod)
    return EmbeddingDimensionReport(expected=_expected, actual=typmod, status="ok")


async def _run_startup_checks() -> None:
    """启动期只读体检（失败仅告警）。"""
    try:
        await probe_embedding_dimension()
    except Exception as exc:  # pragma: no cover - probe 内部已兜底
        logger.warning("startup embedding check failed", error=str(exc)[:300])


async def close_pg() -> None:
    global _pool, _engine
    async with _get_pool_lock():
        if _pool:
            await _pool.close()
            _pool = None
        if _engine:
            await _engine.dispose()
            _engine = None


def get_pg_pool() -> asyncpg.Pool:
    if not _pool:
        raise RuntimeError("Postgres pool not initialized")
    return _pool


@asynccontextmanager
async def _acquire() -> AsyncIterator[asyncpg.Connection]:
    """从连接池获取连接（自动释放）；池未初始化时懒初始化（验证发现：
    Celery worker 进程不会走 FastAPI lifespan，首次使用自动建池）"""
    if _pool is None:
        await init_pg()
    # get_pg_pool() 在池仍为空时抛 RuntimeError，同时把类型收窄为非可选 Pool
    pool = get_pg_pool()
    conn = await pool.acquire()
    try:
        yield conn
    finally:
        await pool.release(conn)


async def fetch(sql: str, *args: object, timeout: float | None = None) -> list[asyncpg.Record]:
    """带熔断保护的查询。

    ``timeout`` 下推到 asyncpg 的语句级超时：没有它，一条失控的查询（例如关键词
    回落的 ``chunk_text LIKE '%词%'`` 全表扫描）会一直占着连接直到整池耗尽，
    而熔断器只有在**调用失败返回之后**才会计数，来不及保护。
    """
    async with _pg_breaker, _acquire() as conn:
        if timeout is None:
            rows: list[asyncpg.Record] = await conn.fetch(sql, *args)
        else:
            rows = await conn.fetch(sql, *args, timeout=timeout)
        return rows


async def execute(sql: str, *args: object) -> str:
    """带熔断保护的写入"""
    async with _pg_breaker, _acquire() as conn:
        result: str = await conn.execute(sql, *args)
        return result


async def fetchval(sql: str, *args: object) -> object:
    """带熔断保护的标量查询"""
    async with _pg_breaker, _acquire() as conn:
        return await conn.fetchval(sql, *args)


async def executemany(sql: str, args: list[tuple]) -> None:
    """带熔断保护的批量写入"""
    async with _pg_breaker, _acquire() as conn:
        await conn.executemany(sql, args)


@asynccontextmanager
async def transaction() -> AsyncIterator[asyncpg.Connection]:
    """带熔断保护的数据库事务"""
    async with _pg_breaker, _acquire() as conn, conn.transaction():
        yield conn
