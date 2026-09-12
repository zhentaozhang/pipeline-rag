from __future__ import annotations

from sqlalchemy import BigInteger, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.models.base import TimestampMixin
from app.db.session import Base


class Tenant(Base, TimestampMixin):
    """租户表。

    `tenant.code` 是对外稳定标识，会话/文档/知识域等表的 `tenant_id` 均存该编码。
    """

    __tablename__ = "tenant"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    code: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    config_json: Mapped[str | None] = mapped_column(Text, nullable=True)
