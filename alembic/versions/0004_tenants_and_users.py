"""add tenant and app_user tables, extend admin_user

Revision ID: 0004_tenants_and_users
Revises: 0003_add_session_user_id
Create Date: 2026-11-05 10:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0004_tenants_and_users"
down_revision: str | None = "0003_add_session_user_id"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "tenant",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("code", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("status", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("config_json", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("code", name="uk_tenant_code"),
    )

    op.create_table(
        "app_user",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("tenant_id", sa.String(length=64), nullable=False),
        sa.Column("external_id", sa.String(length=128), nullable=False),
        sa.Column("display_name", sa.String(length=64), nullable=True),
        sa.Column("password_hash", sa.String(length=128), nullable=True),
        sa.Column("status", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tenant_id", "external_id", name="uk_app_user_tenant_external"),
    )
    op.create_index("ix_app_user_tenant_id", "app_user", ["tenant_id"], unique=False)

    op.add_column(
        "admin_user",
        sa.Column("tenant_id", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "admin_user",
        sa.Column("role", sa.String(length=32), server_default="platform_admin", nullable=False),
    )
    op.create_index("ix_admin_user_tenant_id", "admin_user", ["tenant_id"], unique=False)

    # 默认租户：存量会话/文档都落在该租户下
    op.execute(
        "INSERT IGNORE INTO tenant (id, code, name, status, created_at, updated_at) "
        "VALUES (1, 'default', '默认租户', 1, NOW(), NOW())"
    )


def downgrade() -> None:
    op.drop_index("ix_admin_user_tenant_id", table_name="admin_user")
    op.drop_column("admin_user", "role")
    op.drop_column("admin_user", "tenant_id")
    op.drop_index("ix_app_user_tenant_id", table_name="app_user")
    op.drop_table("app_user")
    op.drop_table("tenant")
