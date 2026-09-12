"""启动期的幂等自检与后台守护任务。

这些函数都只在 lifespan 里被调用一次，从 main.py 抽出来是为了让
"启动时到底做了什么"有独立的阅读单元，而不是埋在 400 行的 lifespan 里。
"""

from __future__ import annotations

import asyncio
import contextlib
import json

import structlog

from app.config import get_settings

logger = structlog.get_logger(__name__)

CANCEL_CHANNEL = "pipeline_rag:session:cancel"


async def seed_admin_user() -> None:
    """启动时确保管理员用户存在，密码使用 bcrypt 哈希。"""
    from app.common.password import BCRYPT_MAX_BYTES, hash_password
    from app.db.repositories import AuthRepository
    from app.db.session import get_session_factory

    settings = get_settings()
    username = settings.jwt.admin_username
    password = settings.jwt.admin_password

    # JWT_ADMIN_PASSWORD 未配置时不创建账号：默认口令 admin123456 会让任何
    # 照抄 .env.example 的部署都存在一个全网可登录的后台账号。账号应通过
    # 显式配置口令或 scripts/create_app_user.py 建立。
    if not password or not password.strip():
        logger.info("admin seeding skipped: JWT_ADMIN_PASSWORD not configured")
        return

    sf = get_session_factory()
    if sf is None:
        raise RuntimeError("session factory not initialized")
    async with sf() as session:
        if await AuthRepository.get_admin_user(session, username) is None:
            # bcrypt 只取前 72 字节（见 app/common/password.py），超长口令会被截断。
            # 截断后的口令仍能登录，但"我配了 100 字节的口令"这个预期是错的，
            # 所以在建号时显式告警，而不是等到登录时发现后半段不生效。
            encoded_len = len(password.encode("utf-8"))
            if encoded_len > BCRYPT_MAX_BYTES:
                logger.warning(
                    "admin password truncated to bcrypt limit",
                    encoded_bytes=encoded_len,
                    limit=BCRYPT_MAX_BYTES,
                )
            hashed = hash_password(password)
            await AuthRepository.create_admin_user(session, username=username, password_hash=hashed)
            logger.info("admin user created", username=username)
        else:
            logger.debug("admin user already exists", username=username)


async def assert_session_user_id_column() -> None:
    """启动自检：确认 conversation_session.user_id 列已存在。

    该列由 alembic 0003_add_session_user_id 建立。历史上这里直接执行
    ALTER TABLE 做"自愈"，但那会让每个 worker 在启动期发 DDL、与迁移竞争，
    并把"迁移没跑"这一事实掩盖成一条 warning。现在改为只读校验：
    缺列即告警并提示执行迁移，不在运行期改 schema。
    """
    from sqlalchemy import text

    from app.db.session import get_session_factory

    sf = get_session_factory()
    if sf is None:
        return
    try:
        async with sf() as session:
            result = await session.execute(
                text("SHOW COLUMNS FROM conversation_session LIKE 'user_id'")
            )
            if not result.fetchall():
                logger.error(
                    "conversation_session.user_id missing",
                    hint="请执行 alembic upgrade head（0003_add_session_user_id）",
                )
    except Exception as e:
        logger.warning("session user_id column check failed", error=str(e))


async def sync_knowledge_routes() -> None:
    """同步知识路由索引（一次性全量同步）。失败不阻塞启动，下次查询会重试。"""
    from app.infra.route_indexer import sync_all_routes

    try:
        await sync_all_routes()
        logger.info("knowledge route index synced")
    except Exception:
        logger.warning("knowledge route index sync failed, will retry at next query", exc_info=True)


async def cancel_subscriber() -> None:
    """监听 Redis 中的跨 Worker / 跨实例会话取消广播。"""
    from app.chat.task_info import ChatRuntimeRegistry
    from app.infra.redis_lease import get_redis

    backoff = 1.0
    while True:
        pubsub = None
        try:
            redis = get_redis()
            pubsub = redis.pubsub()
            await pubsub.subscribe(CANCEL_CHANNEL)
            backoff = 1.0
            async for message in pubsub.listen():
                if message and message.get("type") == "message":
                    try:
                        raw_data = message.get("data", "{}")
                        payload = (
                            json.loads(raw_data)
                            if isinstance(raw_data, str)
                            else json.loads(raw_data.decode("utf-8"))
                        )
                        cid = payload.get("cid")
                        if cid:
                            task = ChatRuntimeRegistry.get(cid)
                            if task and not task.cancelled:
                                task.cancel()
                                logger.info(
                                    "session cancel received via redis pubsub", conversation_id=cid
                                )
                    except Exception:
                        logger.warning("failed to process cancel broadcast message", exc_info=True)
        except asyncio.CancelledError:
            break
        except Exception:
            logger.warning(
                "cancel subscriber connection error, reconnecting",
                backoff_seconds=backoff,
                exc_info=True,
            )
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2.0, 30.0)
        finally:
            if pubsub is not None:
                with contextlib.suppress(Exception):
                    await pubsub.unsubscribe(CANCEL_CHANNEL)
                    await pubsub.close()
