"""健康检查服务层：缓存化、可聚合的基础设施与 LLM 探测。

覆盖 MySQL / PG / Redis / ES / MinIO / Neo4j、Chat 与 Embedding Provider、熔断器状态，
TTL 缓存默认 15s，并持有启动完成标记。"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import structlog

logger = structlog.get_logger(__name__)

# ── 启动完成标记 ─────────────────────────────────────────────────────────
_startup_complete: bool = False


def mark_startup_complete() -> None:
    global _startup_complete
    _startup_complete = True
    logger.info("health.startup_complete")


def is_startup_complete() -> bool:
    return _startup_complete


# ── 缓存层 ──────────────────────────────────────────────────────────────

_health_cache: dict[str, Any] | None = None
_health_cache_time: float = 0.0
_HEALTH_CACHE_TTL: float = 15.0
# 缓存跨越多个 asyncio 任务（每个 /health/ready 请求一个）+ 多线程（线程池里
# 也可能读），无锁时并发刷新会出现"读到半成品 dict"或时间戳与内容错配。
_cache_lock = asyncio.Lock()


def _cached_health() -> dict[str, Any] | None:
    """缓存有效则返回快照，否则返回 None。

    刻意返回缓存值本身而不是 bool：`if _is_cache_valid(): return _health_cache`
    这种写法让 mypy 无法把 Optional 收窄（判定函数和取值是两次独立读全局），
    只能挂 `# type: ignore[return-value]`。把判定与取值合并成一个函数，
    类型就自洽了。
    """
    if _health_cache is None:
        return None
    if (time.monotonic() - _health_cache_time) >= _HEALTH_CACHE_TTL:
        return None
    return _health_cache


async def _probe_mysql() -> dict[str, Any]:
    from sqlalchemy import text

    from app.db.session import get_session_factory

    session_factory = get_session_factory()
    if session_factory is None:
        return {"status": "not_initialized"}
    try:
        async with session_factory() as s:
            await s.execute(text("SELECT 1"))
        return {"status": "up"}
    except Exception as e:
        return {"status": "down", "error": str(e)}


async def _probe_postgresql() -> dict[str, Any]:
    from app.infra.pg import _pool

    if _pool is None:
        return {"status": "not_initialized"}
    conn = None
    try:
        conn = await _pool.acquire()
        await conn.fetchval("SELECT 1")
        return {"status": "up"}
    except Exception as e:
        return {"status": "down", "error": str(e)}
    finally:
        # 必须 try/finally：探测失败（超时/SQL 错误）时若不归还，连接会一直
        # 挂在这个协程栈上，asyncpg 池 max_size=25，25 次失败的 healthcheck
        # 就能把池耗尽，此后所有检索请求都卡在 acquire 上。
        if conn is not None:
            try:
                await _pool.release(conn)
            except Exception:
                logger.warning("health.postgres.release_failed", exc_info=True)


async def _probe_redis() -> dict[str, Any]:
    from app.infra.redis_lease import _redis

    if _redis is None:
        return {"status": "not_initialized"}
    try:
        await _redis.ping()
        return {"status": "up"}
    except Exception as e:
        return {"status": "down", "error": str(e)}


async def _probe_elasticsearch() -> dict[str, Any]:
    from app.infra.es import _es

    if _es is None:
        return {"status": "not_initialized"}
    try:
        await _es.ping()
        return {"status": "up"}
    except Exception as e:
        return {"status": "down", "error": str(e)}


async def _probe_minio() -> dict[str, Any]:
    from app.infra.minio import _client

    if _client is None:
        return {"status": "not_initialized"}
    try:
        await asyncio.to_thread(_client.list_buckets)
        return {"status": "up"}
    except Exception as e:
        return {"status": "down", "error": str(e)}


async def _probe_neo4j() -> dict[str, Any]:
    from app.infra.neo4j import get_neo4j

    driver = get_neo4j()
    if driver is None:
        return {"status": "disabled"}
    try:
        async with driver.session() as session:
            result = await session.run("RETURN 1 AS ok")
            await result.consume()
        return {"status": "up"}
    except Exception as e:
        return {"status": "down", "error": str(e)}


async def _probe_llm() -> dict[str, Any]:
    from app.common.llm_client import get_chat_client
    from app.config import get_settings

    settings = get_settings()
    if not settings.llm.base_url or not settings.llm.api_key:
        return {"status": "not_configured"}
    client = get_chat_client()
    if client is None:
        return {"status": "not_initialized"}
    try:
        await client.models.list()
        return {"status": "up"}
    except Exception as e:
        return {"status": "down", "error": str(e)}


async def _probe_embedding() -> dict[str, Any]:
    from app.common.llm_client import get_embedding_client
    from app.config import get_settings

    settings = get_settings()
    if not settings.llm.embedding_base_url and not settings.llm.base_url:
        return {"status": "not_configured"}
    client = get_embedding_client()
    if client is None:
        return {"status": "not_initialized"}
    try:
        await client.models.list()
        return {"status": "up"}
    except Exception as e:
        return {"status": "down", "error": str(e)}


def _collect_circuit_breakers() -> list[dict[str, Any]]:
    from app.infra.circuit_breaker import CircuitBreakerRegistry
    from app.safety.enums import CircuitState

    return [
        {
            "name": name,
            "state": state.value,
            "available": state != CircuitState.OPEN,
        }
        for name, state in CircuitBreakerRegistry.all_states().items()
    ]


async def check_all() -> dict[str, Any]:
    """汇总所有依赖的探测结果（15s TTL 缓存）。

    用锁串行化"检查缓存 → 探测 → 写缓存"，避免并发请求同时判定缓存失效后
    一起轰下游（每项探测都有 3s 超时，8 个并发请求 = 8 倍压力）。
    锁内只允许一个协程探测；其余协程等锁后直接命中新缓存。
    """
    global _health_cache, _health_cache_time

    async with _cache_lock:
        cached = _cached_health()
        if cached is not None:
            return cached
        return await _refresh_health()


async def _refresh_health() -> dict[str, Any]:
    global _health_cache, _health_cache_time

    probe_defs: list[tuple[str, Any]] = [
        ("mysql", _probe_mysql()),
        ("postgresql", _probe_postgresql()),
        ("redis", _probe_redis()),
        ("elasticsearch", _probe_elasticsearch()),
        ("minio", _probe_minio()),
        ("neo4j", _probe_neo4j()),
        ("llm", _probe_llm()),
        ("embedding", _probe_embedding()),
    ]

    async def _run_one(name: str, coro: Any) -> tuple[str, dict[str, Any]]:
        # 逐项超时（B1-7）：某个下游连接挂死时，探测本身返回 down 而不是拖垮整个
        # healthcheck。超时上限由 HEALTH_PROBE_TIMEOUT_SECONDS 控制（默认 3.0s）。
        from app.config import get_settings

        timeout = float(getattr(get_settings().health, "probe_timeout_seconds", 3.0) or 3.0)
        if timeout <= 0:
            timeout = 3.0
        try:
            return name, await asyncio.wait_for(coro, timeout=timeout)
        except TimeoutError:
            return name, {"status": "down", "error": f"probe timed out after {timeout}s"}
        except Exception as e:
            return name, {"status": "error", "error": str(e)}

    raw = await asyncio.gather(*[_run_one(n, c) for n, c in probe_defs])
    results: dict[str, Any] = dict(raw)

    degraded = any(
        v.get("status") in ("down", "error", "not_initialized") for v in results.values()
    )

    payload: dict[str, Any] = {
        "status": "degraded" if degraded else "ok",
        "startup_complete": _startup_complete,
        "checks": results,
        "circuit_breakers": _collect_circuit_breakers(),
    }

    _health_cache = payload
    _health_cache_time = time.monotonic()
    return payload


def invalidate_cache() -> None:
    global _health_cache, _health_cache_time
    _health_cache = None
    _health_cache_time = 0.0
