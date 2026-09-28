"""租户表模型。"""

from __future__ import annotations

from sqlalchemy import BigInteger, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.models.base import TimestampMixin
from app.db.session import Base


class Tenant(Base, TimestampMixin):
    """租户表。

    `tenant.code` 是对外稳定标识，会话/文档/知识域等表的 `tenant_id` 均存该编码。
    """

    __tablename__ = "tenant"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    code: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    config_json: Mapped[str | None] = mapped_column(Text, nullable=True)

    # 与 0004_tenants_and_users 迁移保持一致：唯一约束名 uk_tenant_code。
    # 不要用 `unique=True`/`index=True`——那会推导出 `ix_tenant_code` 唯一索引，
    # 与迁移里的命名唯一约束不是同一对象，autogenerate 会持续报差异。
    __table_args__ = (UniqueConstraint("code", name="uk_tenant_code"),)
