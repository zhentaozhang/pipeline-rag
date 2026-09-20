"""append-only memory summary snapshots

Revision ID: 0006_memory_snapshot
Revises: 0005_tenant_indexes
Create Date: 2026-12-01 09:00:00.000000

摘要从「就地改写一行」改为「追加快照 + 指针镜像」：新表只追加，指针表保留原样。
回填把现有指针行的内容作为 v1 快照写入，便于后续对照与回滚。
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0006_memory_snapshot"
down_revision: str | None = "0005_tenant_indexes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "pipeline_rag_chat_summary_snapshot",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("dialogue_code", sa.String(length=64), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("covered_exchange_id", sa.BigInteger(), nullable=True),
        sa.Column("covered_exchange_count", sa.Integer(), nullable=True),
        sa.Column("summary_text", sa.Text(), nullable=True),
        sa.Column("summary_json", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_pipeline_rag_chat_summary_snapshot_dialogue_code",
        "pipeline_rag_chat_summary_snapshot",
        ["dialogue_code"],
        unique=False,
    )

    # 回填：现有指针行内容作为 v1 快照
    bind = op.get_bind()
    bind.execute(
        sa.text(
            """
            INSERT INTO pipeline_rag_chat_summary_snapshot
                (dialogue_code, version, covered_exchange_id, covered_exchange_count,
                 summary_text, summary_json)
            SELECT dialogue_code, COALESCE(summary_version, 1), covered_exchange_id,
                   covered_exchange_count, summary_text, summary_json
            FROM pipeline_rag_chat_memory_summary
            WHERE summary_json IS NOT NULL OR summary_text IS NOT NULL
            """
        )
    )


def downgrade() -> None:
    op.drop_index(
        "ix_pipeline_rag_chat_summary_snapshot_dialogue_code",
        table_name="pipeline_rag_chat_summary_snapshot",
    )
    op.drop_table("pipeline_rag_chat_summary_snapshot")
