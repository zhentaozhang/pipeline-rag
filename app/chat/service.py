"""对话主服务：一次流式请求的启动编排、分支选择与收尾。

BusinessChatService 只做流程串联——建启动计划、抢租约、注册任务，然后在
闲聊硬旁路 / 缓存回放 / 完整执行三条分支里选一条产出 SSE，最后交给 finalize 收尾。
三条分支的 yield 顺序全部留在 _stream_impl 内，阶段细节下沉到本模块私有函数。
租约与缓存的边界口径见 docs/engineering-notes.md「app/chat/service.py」。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.chat.memory_service import PersistentConversationMemoryService
from app.chat.response_cache import CacheHit
from app.chat.response_cache import lookup as cache_lookup
from app.chat.response_cache import store as cache_store
from app.chat.runtime_cleanup import release_runtime
from app.chat.service_executor import StreamContext, execute_stream
from app.chat.service_finalizer import finalize_stream, handle_cancelled_stream, handle_error_stream
from app.chat.service_utils import (
    StreamChunkTimeoutError,
    _async_generator_with_timeout,
    _build_error_message,
    _format_current_date,
    _normalize_conversation_id,
    _normalize_question,
    _parse_required_chat_mode,
)
from app.chat.state_machine import ConversationState
from app.chat.store import ConversationArchiveStore
from app.chat.support import StreamEventMetadata
from app.chat.task_info import ChatRuntimeRegistry, ChatTaskInfo
from app.common.enums import chat_mode_label
from app.common.sse import SSEEventType, sse_event
from app.common.tenant import Identity, get_current_identity, identity_scope
from app.common.timeutil import today_local
from app.config import get_settings
from app.contracts.conversation import StreamLaunchPlan
from app.eventbus.bus import bus
from app.eventbus.events import ConversationStartedPayload, Event
from app.infra.id_generator import next_id_int
from app.infra.redis_lease import RedisLeaseManager
from app.orchestrator.intent_detector import resolve_deterministic_chitchat

if TYPE_CHECKING:
    from app.contracts.conversation import ChatRequest

logger = structlog.get_logger(__name__)
settings = get_settings()

# 三条分支写进 exchange.execution_mode 的取值，便于线上区分"没调模型"的两条路径
_CHITCHAT_EXECUTION_MODE = "chitchat_fast_path"
_CACHE_HIT_EXECUTION_MODE = "cache_hit"

# SSE 事件的 JSON 文本里没有空格，判型只能按这个精确子串（两处共用，避免各写各的）
_CLEAR_ANSWER_MARK = '"type": "clear_answer"'
_REVIEW_MARK = '"type": "review"'
_TEXT_MARK = '"type": "text"'
_CACHEABLE_EVENT_MARKS = (
    '"type": "text"',
    '"type": "reference"',
    '"type": "recommend"',
    '"type": "done"',
)


@dataclass
class _StreamState:
    """流式执行的临时可变状态，封装 out-params 避免函数签名膨胀"""

    full_answer: list[str] = field(default_factory=list)
    collected_references: list[dict] = field(default_factory=list)
    collected_recommendations: list[str] = field(default_factory=list)
    turn_failed: bool = False
    turn_stopped: bool = False
    last_error_message: str = ""


def _sse_json(payload: dict[str, Any]) -> str:
    """按前端约定的 data 行格式序列化（中文不转义）。"""
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _user_key(request: Any, identity: Identity) -> str | None:
    """已认证用户取 user_id，渠道用户退回 user_key。"""
    return identity.user_id if identity.authenticated else getattr(request, "user_key", None)


def _build_launch_plan(
    *,
    request: ChatRequest,
    conversation_id: str,
    question: str,
    current_date_text: str,
    today: Any,
) -> StreamLaunchPlan:
    """把原始请求归一成启动计划：模式、日期、文档范围在这里定死。"""
    return StreamLaunchPlan(
        conversation_id=conversation_id,
        question=question,
        chat_mode=_parse_required_chat_mode(request.chat_mode),
        doc_ids=request.doc_ids,
        current_date=today.isoformat(),
        current_date_text=current_date_text,
    )


async def _bootstrap_session(
    get_session: Any,
    *,
    conversation_id: str,
    question: str,
    user_key: str | None,
    identity: Identity,
) -> Any:
    """短事务查找或创建会话，立即归还连接；后续只用到 session.id。"""
    async with get_session() as db:
        store = ConversationArchiveStore(db)
        session, _ = await store.find_or_create_session(
            conversation_id,
            question,
            user_id=user_key,
            tenant_id=identity.tenant_id,
            identity=identity,
        )
    return session


def _new_task(
    *,
    request: ChatRequest,
    conversation_id: str,
    question: str,
    user_key: str | None,
    current_date_text: str,
    today: Any,
) -> ChatTaskInfo:
    """建任务上下文并推进到 LOCK_ACQUIRED；此时 plan 还没算出来，留空。"""
    task = ChatTaskInfo(
        conversation_id=conversation_id,
        question=question,
        chat_mode=request.chat_mode,
        current_date=today.isoformat(),
        current_date_text=current_date_text,
        user_key=user_key,
        plan=None,
    )
    if hasattr(request, "model_name"):
        task.model_name = request.model_name
    task.sm.transition(ConversationState.LOCK_ACQUIRED)
    return task


async def _register_task(
    task: ChatTaskInfo,
    *,
    conversation_id: str,
    exchange_id: int,
    chat_mode: Any,
) -> None:
    """写事件元数据、注册运行时并广播 conversation.started。"""
    task.event_metadata = StreamEventMetadata(
        conversation_id=conversation_id,
        exchange_id=exchange_id,
    )

    # 同会话上一次残留的任务直接替换，否则新请求永远拿不到注册位
    if not ChatRuntimeRegistry.register(task):
        ChatRuntimeRegistry.replace(task)
    task.sm.transition(ConversationState.REGISTERED)

    await bus.emit(
        Event(
            name="conversation.started",
            # chat_mode 为 IntEnum，进入 SSE 载荷前必须归一为字符串标签
            payload=ConversationStartedPayload(
                question=task.question, chat_mode=chat_mode_label(chat_mode)
            ),
            conversation_id=conversation_id,
            exchange_id=exchange_id,
        )
    )


async def _open_exchange(
    get_session: Any,
    *,
    exchange_id: int,
    conversation_id: str,
    session: Any,
    question: str,
    execution_mode: str,
) -> None:
    """三条分支共用：先落 exchange，收尾阶段才能 complete_exchange 成功。"""
    async with get_session() as db:
        store = ConversationArchiveStore(db)
        await store.start_exchange(
            exchange_id=exchange_id,
            conversation_id=conversation_id,
            session_id=session.id,
            question=question,
            execution_mode=execution_mode,
        )


def _replay_events(hit: CacheHit, exchange_id: int) -> list[str]:
    """回放缓存事件，只把 exchangeId 换成本次真实值，其余字段原样。"""
    replayed: list[str] = []
    for raw in hit.events:
        line = raw.strip()
        if line.startswith("data:"):
            try:
                payload = json.loads(line[len("data:") :].strip())
            except ValueError:
                payload = None
            if isinstance(payload, dict) and payload.get("exchangeId") is not None:
                payload["exchangeId"] = exchange_id
                raw = _sse_json(payload)
        replayed.append(raw)
    return replayed


async def _lookup_cached(
    get_session: Any,
    *,
    request: ChatRequest,
    identity: Identity,
    conversation_id: str,
    question: str,
    chat_mode: Any,
) -> CacheHit | None:
    """短事务查响应缓存；只有无历史的 RETRIEVAL 类问答会命中。"""
    async with get_session() as db:
        return await cache_lookup(
            db,
            conversation_id,
            question,
            chat_mode_label(chat_mode),
            request.doc_ids,
            tenant_id=identity.tenant_id,
        )


async def _store_cached(
    get_session: Any,
    *,
    request: ChatRequest,
    identity: Identity,
    conversation_id: str,
    question: str,
    chat_mode: Any,
    collected_events: list[str],
    answer: str,
) -> None:
    """短事务独立写入缓存，只存可回放的 text/reference/recommend/done 事件。"""
    cacheable_events = [
        e for e in collected_events if any(mark in e for mark in _CACHEABLE_EVENT_MARKS)
    ]
    async with get_session() as db:
        await cache_store(
            db,
            conversation_id,
            question,
            chat_mode_label(chat_mode),
            request.doc_ids,
            cacheable_events,
            answer,
            tenant_id=identity.tenant_id,
        )


async def _stream_execution(
    *,
    task: ChatTaskInfo,
    conversation_id: str,
    temp_exchange_id: int,
    question: str,
    request: ChatRequest,
    chat_mode: Any,
    current_date_text: str,
    session: Any,
    lease_mgr: Any,
    state: _StreamState,
    trade_id: str | None,
    get_session: Any,
    collected_events: list[str],
) -> AsyncIterator[str]:
    """完整执行分支：套一层超时，把事件原样转给前端并收集可缓存事件。

    execute_stream 不再由长 session 上下文包裹：记忆加载与 exchange 预持久化在它内部
    按需开短事务并立即归还连接池，SSE 跨越数十秒的生成周期全程零持有数据库连接。
    """
    async for event in _async_generator_with_timeout(
        execute_stream(
            StreamContext(
                task=task,
                conversation_id=conversation_id,
                temp_exchange_id=temp_exchange_id,
                question=question,
                request=request,
                chat_mode=chat_mode_label(chat_mode),
                current_date_text=current_date_text,
                session=session,
                lease_mgr=lease_mgr,
                state=state,
                trace_id=trade_id,
                get_session=get_session,
            )
        ),
        timeout=settings.rag.stream_timeout_seconds,
    ):
        # 正文被清空/复审时，之前收进来的 text 事件已经作废，不能进缓存
        if _CLEAR_ANSWER_MARK in event or _REVIEW_MARK in event:
            collected_events[:] = [e for e in collected_events if _TEXT_MARK not in e]
        collected_events.append(event)
        yield event


async def _finalize(
    get_session: Any,
    *,
    task: ChatTaskInfo,
    question: str,
    conversation_id: str,
    temp_exchange_id: int,
    state: _StreamState,
    acquired: bool,
    lease_mgr: Any,
    session: Any,
) -> None:
    """收尾必须跑在 finally 里：落库、记忆、指标与租约释放都挂在它上面。"""
    async with get_session() as db:
        await finalize_stream(
            db=db,
            task=task,
            plan=task.plan,
            question=question,
            conversation_id=conversation_id,
            temp_exchange_id=temp_exchange_id,
            state=state,
            acquired=acquired,
            lease_mgr=lease_mgr,
            memory_service=PersistentConversationMemoryService(db),
            archive_store=ConversationArchiveStore(db),
            session=session,
        )


class BusinessChatService:
    """
    对话主流程协调器。
    仅负责流程串联，具体业务下沉至各子服务。
    支持短事务连接模式，长生成周期零持有数据库连接。
    """

    def __init__(
        self,
        db: AsyncSession | None = None,
        session_factory: async_sessionmaker[AsyncSession] | None = None,
    ) -> None:
        self.db = db
        self._session_factory = session_factory

    @contextlib.asynccontextmanager
    async def _get_session(self) -> AsyncIterator[AsyncSession]:
        """短事务模式获取 DB Session，执行完自动提交/关闭"""
        if self.db is not None:
            try:
                yield self.db
                if self.db.is_active:
                    await self.db.commit()
            except Exception:
                if self.db.is_active:
                    await self.db.rollback()
                raise
        else:
            from app.db.session import get_session_factory

            sf = self._session_factory or get_session_factory()
            if sf is None:
                raise RuntimeError("Session factory not initialized.")
            async with sf() as session:
                try:
                    yield session
                    if session.is_active:
                        await session.commit()
                except Exception:
                    if session.is_active:
                        await session.rollback()
                    raise

    async def stream(
        self,
        request: ChatRequest,
        identity: Identity | None = None,
        trace_id: str | None = None,
    ) -> AsyncIterator[str]:
        """建立请求级身份上下文后执行完整对话流程。

        SSE 生成器可能在请求依赖返回之后才被消费，因此这里显式绑定身份，
        供 Agent 工具等深层调用通过 contextvar 读取，结束后恢复。
        """
        resolved = identity or get_current_identity()
        with identity_scope(resolved):
            async for raw in self._stream_impl(request, resolved, trace_id=trace_id):
                yield raw

    async def _stream_impl(
        self,
        request: ChatRequest,
        identity: Identity,
        trace_id: str | None = None,
    ) -> AsyncIterator[str]:
        """
        完整对话流程，生成 SSE 事件字符串序列。

        完整对话流程：
        buildLaunchPlan → claimLease → bootstrapConversation → createTaskInfo
        → bindClientChannel → activateGeneration → buildConversationExecution
        → executor.execute
        """
        # ── 0/1. 参数规范化与启动计划 ─────────────────────────────────────
        question = _normalize_question(request.question)
        conversation_id = _normalize_conversation_id(request.conversation_id)
        today = today_local()
        current_date_text = _format_current_date(today)
        launch_plan = _build_launch_plan(
            request=request,
            conversation_id=conversation_id,
            question=question,
            current_date_text=current_date_text,
            today=today,
        )
        chat_mode = launch_plan.chat_mode
        user_key = _user_key(request, identity)

        # ── 2. 查找或创建 Session（短事务获取并释放）───────────────────────
        session = await _bootstrap_session(
            self._get_session,
            conversation_id=conversation_id,
            question=question,
            user_key=user_key,
            identity=identity,
        )

        # ── 3. 集群级 Redis 锁（先获取锁再注册任务）───────────────────────
        lease_mgr = RedisLeaseManager(conversation_id)
        acquired = await lease_mgr.acquire()
        if not acquired:
            yield sse_event(
                SSEEventType.ERROR,
                "该会话当前正在执行中，请稍后再试",
                conversation_id=conversation_id,
            )
            yield sse_event(SSEEventType.DONE, conversation_id=conversation_id)
            return

        # P0-2：lease 已持有，从这里开始的任何异常都必须走收尾，否则租约永久续期。
        task = None
        try:
            # ── 4. 构建任务上下文并注册 ───────────────────────────────────
            temp_exchange_id = next_id_int()
            task = _new_task(
                request=request,
                conversation_id=conversation_id,
                question=question,
                user_key=user_key,
                current_date_text=current_date_text,
                today=today,
            )

            # 填充租赁信息到启动计划 / 任务
            launch_plan.lease_key = lease_mgr.lock_name
            launch_plan.lease_owner_token = lease_mgr.lock_token
            task.lease_key = lease_mgr.lock_name
            task.lease_token = lease_mgr.lock_token

            await _register_task(
                task,
                conversation_id=conversation_id,
                exchange_id=temp_exchange_id,
                chat_mode=chat_mode,
            )

            state = _StreamState()

            # ── 0ms 闲聊套话硬旁路：问候/感谢等客套话彻底绕过大模型与数据库检索 ────────
            chitchat_reply = resolve_deterministic_chitchat(question)

            # ── 响应缓存：短事务查询（命中跳过执行，未命中收集回写）────────────
            cached_hit = None
            collected_events: list[str] = []
            if chitchat_reply is None and settings.chat_cache.enabled:
                cached_hit = await _lookup_cached(
                    self._get_session,
                    request=request,
                    identity=identity,
                    conversation_id=conversation_id,
                    question=question,
                    chat_mode=chat_mode,
                )

            try:
                if chitchat_reply is not None:
                    # 闲聊硬旁路直接输出：前置持久化 exchange
                    task.exchange_id = temp_exchange_id
                    await _open_exchange(
                        self._get_session,
                        exchange_id=temp_exchange_id,
                        conversation_id=conversation_id,
                        session=session,
                        question=question,
                        execution_mode=_CHITCHAT_EXECUTION_MODE,
                    )

                    yield _sse_json(
                        {
                            "type": "text",
                            "delta": chitchat_reply,
                            "conversationId": conversation_id,
                            "exchangeId": temp_exchange_id,
                        }
                    )
                    yield _sse_json(
                        {
                            "type": "done",
                            "status": "success",
                            "conversationId": conversation_id,
                            "exchangeId": temp_exchange_id,
                        }
                    )
                    state.full_answer = [chitchat_reply]
                elif cached_hit is not None:
                    # 缓存命中：前置持久化 exchange，确保后续 finalize 能够 complete_exchange 成功落库
                    task.exchange_id = temp_exchange_id
                    await _open_exchange(
                        self._get_session,
                        exchange_id=temp_exchange_id,
                        conversation_id=conversation_id,
                        session=session,
                        question=question,
                        execution_mode=_CACHE_HIT_EXECUTION_MODE,
                    )

                    for raw in _replay_events(cached_hit, temp_exchange_id):
                        yield raw
                    state.full_answer = [cached_hit.answer]
                else:
                    async for event in _stream_execution(
                        task=task,
                        conversation_id=conversation_id,
                        temp_exchange_id=temp_exchange_id,
                        question=question,
                        request=request,
                        chat_mode=chat_mode,
                        current_date_text=current_date_text,
                        session=session,
                        lease_mgr=lease_mgr,
                        state=state,
                        trade_id=trace_id,
                        get_session=self._get_session,
                        collected_events=collected_events,
                    ):
                        yield event

                # 正常结束（非失败/停止且非命中缓存回放）→ 写缓存（短事务独立写入）
                if (
                    cached_hit is None
                    and settings.chat_cache.enabled
                    and not state.turn_failed
                    and not state.turn_stopped
                ):
                    await _store_cached(
                        self._get_session,
                        request=request,
                        identity=identity,
                        conversation_id=conversation_id,
                        question=question,
                        chat_mode=chat_mode,
                        collected_events=collected_events,
                        answer="".join(state.full_answer),
                    )

            except asyncio.CancelledError:
                state.turn_stopped = True
                state.last_error_message = "已停止生成"
                async for event in handle_cancelled_stream(
                    task, task.plan, conversation_id, temp_exchange_id
                ):
                    yield event

            except StreamChunkTimeoutError as exc:
                state.turn_failed = True
                state.last_error_message = str(exc) or "生成超时"
                async for event in handle_error_stream(
                    task, task.plan, exc, conversation_id, temp_exchange_id
                ):
                    yield event

            except GeneratorExit:
                state.turn_stopped = True
                logger.debug(
                    "client disconnected, stream generator closed", exchange_id=temp_exchange_id
                )
                raise

            except Exception as exc:
                state.turn_failed = True
                state.last_error_message = _build_error_message(exc)
                async for event in handle_error_stream(
                    task, task.plan, exc, conversation_id, temp_exchange_id
                ):
                    yield event

            finally:
                await _finalize(
                    self._get_session,
                    task=task,
                    question=question,
                    conversation_id=conversation_id,
                    temp_exchange_id=temp_exchange_id,
                    state=state,
                    acquired=acquired,
                    lease_mgr=lease_mgr,
                    session=session,
                )
        finally:
            # finalize_stream 内部已有同样的收尾（幂等）；这里兜住 setup 阶段抛错的情况。
            await release_runtime(task, conversation_id, lease_mgr, acquired)
