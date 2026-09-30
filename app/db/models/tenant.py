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

    # 唯一约束用显式命名：unique=True 推导出的索引名与这里的命名约束不是同一对象，
    # 重复 ensure 时会建出两套索引。
    __table_args__ = (UniqueConstraint("code", name="uk_tenant_code"),)
