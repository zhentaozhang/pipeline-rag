"""add tenant composite indexes

Revision ID: 0005_tenant_indexes
Revises: 0004_tenants_and_users
Create Date: 2026-11-05 11:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0005_tenant_indexes"
down_revision: str | None = "0004_tenants_and_users"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index(
        "ix_conversation_session_tenant_user_updated",
        "conversation_session",
        ["tenant_id", "user_id", "updated_at"],
        unique=False,
    )
    op.create_index(
        "ix_pipeline_rag_document_tenant_updated",
        "pipeline_rag_document",
        ["tenant_id", "updated_at"],
        unique=False,
    )
    op.create_index(
        "ix_pipeline_rag_document_chunk_tenant_document",
        "pipeline_rag_document_chunk",
        ["tenant_id", "document_id"],
        unique=False,
    )
    op.create_index(
        "ix_knowledge_scope_tenant_status",
        "pipeline_rag_knowledge_scope_node",
        ["tenant_id", "status"],
        unique=False,
    )
    op.create_index(
        "ix_knowledge_topic_tenant_status",
        "pipeline_rag_knowledge_topic_node",
        ["tenant_id", "status"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        "ix_knowledge_topic_tenant_status", table_name="pipeline_rag_knowledge_topic_node"
    )
    op.drop_index(
        "ix_knowledge_scope_tenant_status", table_name="pipeline_rag_knowledge_scope_node"
    )
    op.drop_index(
        "ix_pipeline_rag_document_chunk_tenant_document",
        table_name="pipeline_rag_document_chunk",
    )
    op.drop_index("ix_pipeline_rag_document_tenant_updated", table_name="pipeline_rag_document")
    op.drop_index("ix_conversation_session_tenant_user_updated", table_name="conversation_session")
