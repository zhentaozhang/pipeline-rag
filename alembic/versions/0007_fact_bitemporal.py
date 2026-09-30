"""user_fact_memory: bitemporal ledger columns

Revision ID: 0007_fact_bitemporal
Revises: 0006_memory_snapshot
Create Date: 2026-12-01 10:30:00.000000

事实记忆从「改写旧行」改为「追加 + 作废」，需要两个时间列与来源列：
valid_at 表示这条事实从何时开始为真，invalid_at 表示何时不再为真（NULL = 仍然成立）。
source 区分用户直述 / 工具输出 / 模型推断，供检索侧排序与人工复核。

该表没有 ORM 模型（全裸 SQL 走 app.infra.pg），所以这里直接用 SQL 加列；
用 IF NOT EXISTS 保持幂等，兼容生产上手工建过表的环境。
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0007_fact_bitemporal"
down_revision: str | None = "0006_memory_snapshot"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "public.user_fact_memory"


def _is_postgresql() -> bool:
    """这条迁移只对 PostgreSQL 有意义。

    alembic/env.py 的 URL 恒为 `settings.mysql.sync_url`，而 user_fact_memory 是
    pgvector 表、DDL 全是 PG 方言（CREATE EXTENSION / timestamptz / vector）。
    在 MySQL 上整段执行会在第一条语句就报 1064，把整条迁移链（含 downgrade /
    autogenerate 断言）一起卡死。非 PG 方言直接跳过，表的创建由启动期的
    `app/infra/pg.py::_ensure_pg_tables` 负责（幂等）。
    用 `op.get_context().dialect` 而不是 `op.get_bind()`：离线模式（alembic --sql）
    下拿不到 bind，但仍然能判方言。
    """
    return op.get_context().dialect.name == "postgresql"


def upgrade() -> None:
    if not _is_postgresql():
        return
    bind = op.get_bind()
    bind.execute(sa.text("CREATE EXTENSION IF NOT EXISTS vector"))
    bind.execute(
        sa.text(
            f"""
            CREATE TABLE IF NOT EXISTS {_TABLE} (
                id BIGINT PRIMARY KEY,
                conversation_id VARCHAR(64) NOT NULL,
                user_key VARCHAR(64),
                content TEXT NOT NULL,
                category VARCHAR(32) NOT NULL DEFAULT 'fact',
                embedding vector NOT NULL,
                source_exchange_id BIGINT,
                create_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                edit_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
    )
    bind.execute(
        sa.text(
            f"""
            ALTER TABLE {_TABLE}
                ADD COLUMN IF NOT EXISTS valid_at timestamptz NOT NULL DEFAULT now(),
                ADD COLUMN IF NOT EXISTS invalid_at timestamptz,
                ADD COLUMN IF NOT EXISTS source text NOT NULL DEFAULT 'model_inferred'
            """
        )
    )
    # 回填：历史行一律视为「自创建以来一直成立」，不让升级把旧记忆全部当成未来事实。
    bind.execute(
        sa.text(
            f"""
            UPDATE {_TABLE}
            SET valid_at = COALESCE(create_time, now())::timestamptz
            WHERE valid_at > now()
            """
        )
    )
    # 检索只读有效行，按 (conversation_id, 时态) 过滤；已有 idx_user_fact_conv 覆盖 conversation_id。
    bind.execute(
        sa.text(
            f"""
            CREATE INDEX IF NOT EXISTS ix_user_fact_valid
            ON {_TABLE} (conversation_id, invalid_at)
            """
        )
    )


def downgrade() -> None:
    if not _is_postgresql():
        return
    bind = op.get_bind()
    bind.execute(sa.text("DROP INDEX IF EXISTS ix_user_fact_valid"))
    bind.execute(
        sa.text(
            f"""
            ALTER TABLE {_TABLE}
                DROP COLUMN IF EXISTS valid_at,
                DROP COLUMN IF EXISTS invalid_at,
                DROP COLUMN IF EXISTS source
            """
        )
    )
