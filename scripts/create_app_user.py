"""创建/更新聊天端用户（按租户）。

用法：
    python -m scripts.create_app_user --tenant acme --tenant-name "Acme 公司" \
        --username alice --password 'change-me' --display-name "Alice"

首次使用会自动创建租户。重复执行会更新密码/显示名，便于运维重置。
"""

from __future__ import annotations

import argparse
import asyncio

import structlog
from sqlalchemy import select

from app.common.password import BCRYPT_MAX_BYTES, hash_password
from app.db.models.app_user import AppUser
from app.db.models.tenant import Tenant
from app.db.session import close_db, get_session_factory, init_db
from app.infra.id_generator import next_id_int

logger = structlog.get_logger(__name__)


async def _run(args: argparse.Namespace) -> None:
    await init_db()
    factory = get_session_factory()
    if factory is None:
        raise RuntimeError("session factory not initialized")

    async with factory() as db:
        tenant = (
            await db.execute(select(Tenant).where(Tenant.code == args.tenant))
        ).scalar_one_or_none()
        if tenant is None:
            tenant = Tenant(
                id=next_id_int(),
                code=args.tenant,
                name=args.tenant_name or args.tenant,
                status=1,
            )
            db.add(tenant)
            await db.flush()
            logger.info("tenant created", tenant=args.tenant)

        user = (
            await db.execute(
                select(AppUser).where(
                    AppUser.tenant_id == args.tenant,
                    AppUser.external_id == args.username,
                )
            )
        ).scalar_one_or_none()
        if len(args.password.encode("utf-8")) > BCRYPT_MAX_BYTES:
            # bcrypt 只取前 72 字节；超长时截断生效而不是报错，但要让运维知道
            logger.warning(
                "password truncated to bcrypt limit",
                encoded_bytes=len(args.password.encode("utf-8")),
                limit=BCRYPT_MAX_BYTES,
            )
        password_hash = hash_password(args.password)

        if user is None:
            user = AppUser(
                id=next_id_int(),
                tenant_id=args.tenant,
                external_id=args.username,
                display_name=args.display_name or args.username,
                password_hash=password_hash,
                status=1,
            )
            db.add(user)
            logger.info("app user created", tenant=args.tenant, username=args.username)
        else:
            user.password_hash = password_hash
            user.display_name = args.display_name or user.display_name
            user.status = 1
            logger.info("app user updated", tenant=args.tenant, username=args.username)

        await db.commit()
    await close_db()


def main() -> None:
    parser = argparse.ArgumentParser(description="创建/更新聊天端租户用户")
    parser.add_argument("--tenant", required=True, help="租户编码，例如 acme")
    parser.add_argument("--tenant-name", default="", help="租户名称（首次创建时使用）")
    parser.add_argument("--username", required=True, help="登录名")
    parser.add_argument("--password", required=True, help="登录密码")
    parser.add_argument("--display-name", default="", help="显示名")
    args = parser.parse_args()
    asyncio.run(_run(args))


if __name__ == "__main__":
    main()
