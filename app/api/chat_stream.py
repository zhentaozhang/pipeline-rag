"""对话 API — /api/chat/stream (SSE 流式对话端点)

断线续传（第二轮架构评审·可以优化 4）：事件同时写入 Redis 缓冲（TTL 3min），
客户端断线后带 `resume` 参数重连 → 服务端重放未消费事件（含 DONE 则直接收尾；
原流仍在执行则重放后进入正常流，由租约锁返回「执行中」提示）。
"""

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from typing import Any

import structlog
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_identity
from app.api.schemas.response import ApiEnvelope, ApiResponse
from app.common.tenant import Identity
from app.config import get_settings
from app.contracts.conversation import ChatRequest

logger = structlog.get_logger(__name__)

_BUFFER_KEY_PREFIX = "pipeline_rag:sse:buf"
_BUFFER_TTL_S = 180
_BUFFER_MAX_EVENTS = 500

# SSE 注释帧：EventSource 规范里以 ":" 开头的行是注释，不会触发事件，
# 因此既不增加前端的 consumed 计数，也不会被写进续传缓冲（见 _with_heartbeat）。
_HEARTBEAT_FRAME = ": keep-alive\n\n"
_HEARTBEAT_QUEUE_SIZE = 256


async def _with_heartbeat(source: AsyncIterator[str], interval: float) -> AsyncIterator[str]:
    """在业务事件之间插入注释帧，防止长思考期间连接被中间代理按空闲回收。

    两种实现都要避免：①把注释帧写进 Redis 缓冲（重放 resume 下标会错位）；
    ②对 `source.__anext__()` 直接 wait_for（超时会取消生成器、把流打断）。
    因此这里用「后台任务泵 + 队列超时读」，超时只取消 `queue.get()`。
    """
    if interval <= 0:
        async for raw in source:
            yield raw
        return

    # 有界队列：客户端读得慢时泵会阻塞在 put，把背压传回上游生成器，
    # 而不是无限缓冲整个回答（原先逐条 yield 天然具备该性质）。
    queue: asyncio.Queue[str | BaseException | None] = asyncio.Queue(maxsize=_HEARTBEAT_QUEUE_SIZE)

    async def _pump() -> None:
        try:
            async for raw in source:
                await queue.put(raw)
        except asyncio.CancelledError:
            raise
        except BaseException as exc:  # 原样交给消费端，不吞异常
            await queue.put(exc)
        finally:
            with contextlib.suppress(asyncio.QueueFull):
                queue.put_nowait(None)

    task = asyncio.create_task(_pump())
    try:
        while True:
            try:
                item = await asyncio.wait_for(queue.get(), timeout=interval)
            except TimeoutError:
                yield _HEARTBEAT_FRAME
                continue
            if item is None:
                return
            if isinstance(item, BaseException):
                raise item
            yield item
    finally:
        task.cancel()
        with contextlib.suppress(BaseException):
            await task


router = APIRouter()


@router.post(
    "/stage/benchmarks",
    summary="阶段耗时基准",
    description="量化能力 #1：从进程内 Prometheus Histogram 计算 Pipeline 各阶段 / LLM / 检索通道 / 对话的 P50/P90/P99 耗时。",
    response_model=ApiEnvelope[Any],
)
async def stage_benchmarks() -> dict:
    from app.observability.percentiles import collect_histogram_quantiles

    def _to_rows(metric: str) -> list[dict]:
        rows = []
        for label_key, quants in collect_histogram_quantiles(metric).items():
            rows.append(
                {
                    "stageCode": label_key,
                    "p50Ms": round(quants.get("0.5", 0.0) * 1000, 1),
                    "p90Ms": round(quants.get("0.9", 0.0) * 1000, 1),
                    "p99Ms": round(quants.get("0.99", 0.0) * 1000, 1),
                }
            )
        return rows

    rows = _to_rows("stage_duration_seconds")
    rows += _to_rows("llm_call_duration_seconds")
    rows += _to_rows("retrieval_channel_duration_seconds")
    rows += _to_rows("exchange_duration_seconds")
    return ApiResponse.ok(data=rows)


def _buffer_key(conversation_id: str, tenant_id: str = "default") -> str:
    from app.common.tenant import tenant_isolation_enabled

    if tenant_isolation_enabled():
        return f"{_BUFFER_KEY_PREFIX}:{tenant_id}:{conversation_id}"
    return f"{_BUFFER_KEY_PREFIX}:{conversation_id}"


async def _append_event(conversation_id: str, raw: str, tenant_id: str = "default") -> None:
    """事件写入 Redis 缓冲（失败静默降级，不影响主流程）"""
    if not conversation_id:
        return
    try:
        from app.infra.redis_lease import get_redis

        redis = get_redis()
        key = _buffer_key(conversation_id, tenant_id)
        await redis.rpush(key, raw)
        await redis.ltrim(key, -_BUFFER_MAX_EVENTS, -1)
        await redis.expire(key, _BUFFER_TTL_S)
    except Exception:
        logger.warning("sse buffer append failed", conversation_id=conversation_id, exc_info=True)


async def _replay_events(
    conversation_id: str, resume: int, tenant_id: str = "default"
) -> list[str]:
    """重放缓冲中第 resume 条之后（0 基）的事件；缓冲不可用返回空列表"""
    if not conversation_id or resume <= 0:
        return []
    try:
        from app.infra.redis_lease import get_redis

        redis = get_redis()
        key = _buffer_key(conversation_id, tenant_id)
        raw = await redis.lrange(key, resume, -1)
        return [str(e) for e in raw]
    except Exception:
        logger.warning("sse buffer replay failed", conversation_id=conversation_id, exc_info=True)
        return []


def _contains_done(events: list[str]) -> bool:
    for raw in events:
        line = raw.strip()
        if line.startswith("data:"):
            line = line[len("data:") :].strip()
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        if payload.get("type") == "done":
            return True
    return False


def get_optional_db() -> AsyncSession | None:
    """流式会话显式可选依赖：流式场景默认走短事务管理，不持有长连接。"""
    return None


@router.post(
    "/stream",
    summary="流式对话",
    description="流式对话主入口，返回 SSE 事件流。支持 RAG 知识问答、联网搜索 Agent、图谱查询等多种执行模式。自动编排查询并分发到对应执行器。断线重连可传 ?resume=N 续传未消费事件。",
    # 响应体是 `text/event-stream`，不能声明 response_model——FastAPI 会默认
    # 认为返回 application/json 并尝试把 StreamingResponse 序列化。
    responses={200: {"content": {"text/event-stream": {}}, "description": "SSE 事件流"}},
)
async def chat_stream(
    request: ChatRequest,
    fastapi_req: Request,
    # 并发优化：移除请求级全程占用 DB 连接的 Depends(get_db)，由 BusinessChatService 内部走短事务生命周期管理
    db: AsyncSession | None = Depends(get_optional_db),
    resume: int = Query(
        default=0, ge=0, le=_BUFFER_MAX_EVENTS, description="已消费事件数（断线续传）"
    ),
    identity: Identity = Depends(get_identity),
) -> StreamingResponse:
    """
    POST /api/chat/stream?resume=N
    流式对话主入口，返回 SSE 流。
    """
    from app.chat.service import BusinessChatService
    from app.chat.service_utils import _normalize_conversation_id

    conversation_id = _normalize_conversation_id(request.conversation_id)
    request.conversation_id = conversation_id

    # 必须在重放 SSE 缓冲之前校验归属：否则知道 cid 即可读到他人事件
    from app.chat.access import assert_stream_session_access

    await assert_stream_session_access(conversation_id, identity)

    async def _event_source():
        # 断线续传：先重放未消费缓冲
        if resume > 0:
            replayed = await _replay_events(conversation_id, resume, identity.tenant_id)
            for raw in replayed:
                yield raw
            if _contains_done(replayed):
                logger.info(
                    "sse resumed from buffer", conversation_id=conversation_id, count=len(replayed)
                )
                return

        # 正常流式执行（事件同步写缓冲，内部短事务解耦连接池）
        trace_id = getattr(getattr(fastapi_req, "state", None), "app_trace_id", None)
        service = BusinessChatService(db)
        async for raw in service.stream(request, identity=identity, trace_id=trace_id):
            await _append_event(conversation_id, raw, identity.tenant_id)
            yield raw

    heartbeat = float(getattr(get_settings().rag, "sse_heartbeat_seconds", 0.0) or 0.0)

    return StreamingResponse(
        _with_heartbeat(_event_source(), heartbeat),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
