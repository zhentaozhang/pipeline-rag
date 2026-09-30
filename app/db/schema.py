"""按 ORM 模型建表：启动期一次幂等 ensure，没有版本化迁移链。

表结构的唯一真源是 `app/db/models` 的 ORM 定义。`create_all(checkfirst=True)` 只建
缺失的表与索引，已存在的表一律不动，所以重复执行安全、也不会改写任何数据。
需要变更已有表结构时由运维显式执行 DDL，启动期不做 ALTER。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import structlog
from sqlalchemy import text

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine

logger = structlog.get_logger(__name__)

# MySQL 具名锁：4 个 uvicorn worker 同时启动时只有一个在建表，其余等它做完。
_SCHEMA_LOCK = "pipeline_rag_schema_init"


async def ensure_schema(engine: AsyncEngine) -> None:
    """建出缺失的表与索引；已存在的结构保持不变。"""
    import app.db.models  # noqa: F401  触发全部模型注册到 Base.metadata
    from app.db.session import Base

    tables = len(Base.metadata.tables)
    async with engine.begin() as conn:
        locked = engine.dialect.name == "mysql"
        if locked:
            await conn.execute(text("SELECT GET_LOCK(:name, 30)"), {"name": _SCHEMA_LOCK})
        try:
            await conn.run_sync(Base.metadata.create_all)
            await _add_missing_columns(conn, engine.dialect.name)
        finally:
            if locked:
                await conn.execute(text("SELECT RELEASE_LOCK(:name)"), {"name": _SCHEMA_LOCK})
    logger.info("database schema ensured", tables=tables)


# 只为"新增可空/有默认值"的列做的加法迁移：create_all 不会 ALTER 已存在的表，
# 而新列一旦被 ORM 引用，缺列会让所有 SELECT 直接 500。这里只允许 ADD，不 DROP、
# 不改类型（那类变更必须由运维显式执行 DDL，启动期不做）。
# 格式：(表名, 列名, 列定义 SQL)
_ADDITIVE_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("chat_model_usage_trace", "prompt_cache_hit_tokens", "INTEGER NOT NULL DEFAULT 0"),
)


async def _add_missing_columns(conn: object, dialect: str) -> None:
    """把 _ADDITIVE_COLUMNS 里尚未存在的列补上（幂等，MySQL/PG 通用）。"""
    for table, column, ddl in _ADDITIVE_COLUMNS:
        try:
            if dialect == "mysql":
                result = await conn.execute(  # type: ignore[attr-defined]
                    text(
                        "SELECT COUNT(*) FROM information_schema.columns "
                        "WHERE table_schema = DATABASE() AND table_name = :t AND column_name = :c"
                    ),
                    {"t": table, "c": column},
                )
            else:
                result = await conn.execute(  # type: ignore[attr-defined]
                    text(
                        "SELECT COUNT(*) FROM information_schema.columns "
                        "WHERE table_name = :t AND column_name = :c"
                    ),
                    {"t": table, "c": column},
                )
            exists = int(result.scalar() or 0) > 0
            if exists:
                continue
            await conn.execute(  # type: ignore[attr-defined]
                text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
            )
            logger.info("schema additive column added", table=table, column=column)
        except Exception:
            # 补列失败不阻断启动（缺列只影响该模块），但必须留痕
            logger.warning(
                "schema additive column failed", table=table, column=column, exc_info=True
            )
