"""
集成测试环境（P3-2）

依赖真实基础设施（MySQL / Postgres+pgvector / ES / Redis / MinIO），
由主 docker-compose 提供。LLM 层统一 mock。

运行方式：
    docker compose up -d            # 起基础设施（或复用已有环境）
    pytest tests/integration -v     # 服务不可达时自动 skip
"""

import socket

import pytest

# ── 服务可达性探测：不可达 → skip（避免 CI/无环境时误报）──────────────


def _probe_tcp(host: str, port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _probe_mysql(settings, timeout: float = 1.0) -> bool:
    if not _probe_tcp(settings.mysql.host, settings.mysql.port, timeout):
        return False
    try:
        from sqlalchemy import create_engine, text

        engine = create_engine(
            settings.mysql.sync_url, connect_args={"connect_timeout": max(1, int(timeout))}
        )
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        engine.dispose()
        return True
    except Exception:
        return False


def _probe_postgres(settings, timeout: float = 1.0) -> bool:
    if not _probe_tcp(settings.postgres.host, settings.postgres.port, timeout):
        return False
    import asyncio

    import asyncpg

    async def _check():
        conn = await asyncio.wait_for(
            asyncpg.connect(
                host=settings.postgres.host,
                port=settings.postgres.port,
                user=settings.postgres.user,
                password=settings.postgres.password,
                database=settings.postgres.db,
            ),
            timeout=timeout,
        )
        await conn.close()
        return True

    try:
        return asyncio.run(_check())
    except Exception:
        return False


def _probe_redis(settings, timeout: float = 1.0) -> bool:
    if not _probe_tcp(settings.redis.host, settings.redis.port, timeout):
        return False
    try:
        import redis

        client = redis.Redis.from_url(settings.redis.url, socket_timeout=timeout)
        client.ping()
        client.close()
        return True
    except Exception:
        return False


@pytest.fixture(scope="session")
def integration_env():
    """全部集成测试的会话级前置：基础设施可达性检查"""
    from app.config import get_settings

    settings = get_settings()
    checks = [
        ("mysql", _probe_mysql(settings)),
        ("postgres", _probe_postgres(settings)),
        ("redis", _probe_redis(settings)),
    ]
    unreachable = [name for name, ok in checks if not ok]
    if unreachable:
        pytest.skip(
            f"集成测试需要基础设施可达且凭据匹配（不可达/未就绪: {', '.join(unreachable)}）。请先 docker compose up -d"
        )
    return settings


@pytest.fixture
async def redis_client():
    """真实 Redis 客户端（独立探测：仅需 Redis 可达；每测试连接 + 清库）"""
    from app.config import get_settings

    s = get_settings()
    if not _probe_redis(s):
        pytest.skip(f"Redis 不可达或凭据不匹配: {s.redis.host}:{s.redis.port}")

    import redis.asyncio as aioredis

    from app.infra.redis_lease import close_redis, init_redis

    await init_redis()
    client = aioredis.from_url(s.redis.url, decode_responses=True)
    await client.flushdb()
    yield client
    await client.flushdb()
    await client.aclose()
    await close_redis()


@pytest.fixture(scope="session")
def mysql_tables(integration_env):
    """测试环境专用建表：绕过历史迁移在全新 MySQL 上的不可重放问题（alembic 已 stamp）"""
    from sqlalchemy import create_engine

    from app.config import get_settings
    from app.db.session import Base

    s = get_settings()
    engine = create_engine(s.mysql.sync_url)
    Base.metadata.create_all(engine)
    engine.dispose()
    return True
