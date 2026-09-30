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
        finally:
            if locked:
                await conn.execute(text("SELECT RELEASE_LOCK(:name)"), {"name": _SCHEMA_LOCK})
    logger.info("database schema ensured", tables=tables)
