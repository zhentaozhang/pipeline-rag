"""用户与租户查询的仓储。"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.app_user import AppUser
from app.db.models.auth import AdminUser
from app.db.models.tenant import Tenant


class AuthRepository:
    @staticmethod
    async def get_admin_user(db: AsyncSession, username: str) -> AdminUser | None:
        """按用户名查询管理员（修复：原实现误用不存在的 AdminUser.account 字段，登录必崩）"""
        row = await db.execute(select(AdminUser).where(AdminUser.username == username))
        return row.scalar_one_or_none()

    @staticmethod
    async def create_admin_user(
        db: AsyncSession, *, username: str, password_hash: str, nickname: str = "Admin"
    ) -> AdminUser:
        user = AdminUser(username=username, password=password_hash, nickname=nickname)
        db.add(user)
        await db.commit()
        return user

    @staticmethod
    async def get_active_tenant(db: AsyncSession, tenant_code: str) -> Tenant | None:
        row = await db.execute(select(Tenant).where(Tenant.code == tenant_code, Tenant.status == 1))
        return row.scalar_one_or_none()

    @staticmethod
    async def get_active_app_user(
        db: AsyncSession, tenant_code: str, external_id: str
    ) -> AppUser | None:
        row = await db.execute(
            select(AppUser).where(
                AppUser.tenant_id == tenant_code,
                AppUser.external_id == external_id,
                AppUser.status == 1,
            )
        )
        return row.scalar_one_or_none()

    @staticmethod
    async def create_app_user(
        db: AsyncSession,
        *,
        user_id: int,
        tenant_id: str,
        external_id: str,
        display_name: str,
        password_hash: str,
        status: int = 1,
    ) -> AppUser:
        user = AppUser(
            id=user_id,
            tenant_id=tenant_id,
            external_id=external_id,
            display_name=display_name,
            password_hash=password_hash,
            status=status,
        )
        db.add(user)
        await db.flush()
        return user

    @staticmethod
    async def create_tenant(
        db: AsyncSession,
        *,
        tenant_id: int,
        code: str,
        name: str,
        status: int = 1,
        config_json: str | None = None,
    ) -> Tenant:
        tenant = Tenant(
            id=tenant_id,
            code=code,
            name=name,
            status=status,
            config_json=config_json,
        )
        db.add(tenant)
        await db.flush()
        return tenant
