"""
运行时任务状态 + 进程级任务注册表

功能：
- ChatTaskInfo: 单次对话的运行时状态（取消标记、token 计数、状态机等）
- ChatRuntimeRegistry: 进程内任务注册，防止同进程重入（配合 Redis 锁双重保护）
"""

from __future__ import annotations

import asyncio
import threading
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.chat.state_machine import ConversationState, ConversationStateMachine
from app.chat.support import StreamEventMetadata
from app.contracts import ChatDebugTrace, ExecutionPlan
from app.observability.llm_metrics import record_token_usage


class ChatTaskInfo(BaseModel):
    """
    单次对话任务的上下文信息
    """

    model_config = ConfigDict(arbitrary_types_allowed=True, protected_namespaces=())

    conversation_id: str
    question: str
    start_time: datetime = Field(default_factory=lambda: datetime.now(UTC))
    plan: ExecutionPlan | None = None
    user_key: str | None = None  # P3 扩展：用户级事实记忆维度（渠道身份，如飞书 open_id）

    # ── 核心辨识字段 ────────────────────────────────────────────────────
    exchange_id: int | None = None
    chat_mode: str | None = None
    trace_id: str | None = None

    # ── 文档选择 ────────────────────────────────────────────────────────
    selected_document_id: str | None = None
    selected_document_name: str | None = None
    selected_task_id: str | None = None

    # ── 租赁锁 ──────────────────────────────────────────────────────────
    lease_key: str | None = None
    lease_token: str | None = None

    # ── 事件元数据 ───────────────────────────────────────────────────────
    event_metadata: StreamEventMetadata | None = None

    # ── SSE 观测上下文 ────────────────────────────────────────────────────
    sink: Any | None = None
    thinking_steps: list[str] = Field(default_factory=list)
    references: list[dict[str, Any]] = Field(default_factory=list)
    used_tools: list[str] = Field(default_factory=list)

    # ── 调试追踪 ────────────────────────────────────────────────────────
    debug_trace: ChatDebugTrace | None = None

    # ── 日期 ────────────────────────────────────────────────────────────
    current_date: str = ""
    current_date_text: str = ""

    # ── 运行时缓冲 ──────────────────────────────────────────────────────
    answer_buffer: list[str] = Field(default_factory=list)

    # ── 性能指标 ────────────────────────────────────────────────────────
    _first_response_time_ms: int = 0

    # ── P1-c：与质量自审并发预跑的引用校验任务 ───────────────────────────
    _citation_task: Any | None = None

    # ── P1：RAG 在线评估的待提交参数（由 RagChatExecutor 采样后写入）──────
    _pending_eval: dict[str, Any] | None = None

    # ── 终态保护 ────────────────────────────────────────────────────────
    finalized: bool = False

    # ── 降级可见性（B2-1）：本轮是否走了"降级路径" ──────────────────────
    # 语义：答案不是正常检索/生成链路产出的（并行计划缺失、子任务拓扑成环等）。
    # 作用：这类轮次不得写进长期记忆，否则"没回答"会变成下一轮的事实依据。
    degraded: bool = False
    degradation_reasons: list[str] = Field(default_factory=list)

    # ── 流量控制 ────────────────────────────────────────────────────────
    cancelled: bool = False
    tokens_used: int = 0
    model_call_count: int = 0
    tool_call_count: int = 0

    # ── Token 用量（原 ModelUsageTracker，已内联至此） ──────────────────
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    # prompt cache 命中的输入 token（usage.prompt_tokens_details.cached_tokens）。
    # 落库时进 ChatModelUsageTrace.prompt_cache_hit_tokens，成本折扣与命中率都读它。
    prompt_cache_hit_tokens: int = 0
    model_name: str = "unknown"

    # ── 运行时依赖（exclude → 不参与序列化） ────────────────────────────
    tracer: Any | None = Field(default=None, exclude=True)
    _cancel_event: asyncio.Event | None = None
    _state_machine: ConversationStateMachine | None = None
    _background_tasks: set[asyncio.Task[Any]] | None = None

    def __init__(self, **data: Any) -> None:
        super().__init__(**data)
        self._cancel_event = asyncio.Event()
        self._lock = threading.Lock()
        self._state_machine = ConversationStateMachine()
        self._background_tasks = set()

    @property
    def sm(self) -> ConversationStateMachine:
        if self._state_machine is None:
            self._state_machine = ConversationStateMachine()
        return self._state_machine

    @property
    def conv_state(self) -> ConversationState:
        return self.sm.state

    def track_background_task(self, task: asyncio.Task[Any]) -> asyncio.Task[Any]:
        """注册并跟踪生命周期内的后台并发任务"""
        if self._background_tasks is None:
            self._background_tasks = set()
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    def cancel_background_tasks(self) -> None:
        """取消并清理所有未完成的后台任务"""
        if self._background_tasks:
            for t in list(self._background_tasks):
                if not t.done():
                    t.cancel()
            self._background_tasks.clear()
        if self._citation_task is not None:
            if hasattr(self._citation_task, "done") and not self._citation_task.done():
                self._citation_task.cancel()
            self._citation_task = None

    def finalize(self) -> bool:
        """带锁确保只执行一次终结（CAS 语义）"""
        with self._lock:
            if self.finalized:
                return False
            self.finalized = True
            self.cancel_background_tasks()
            return True

    def add_token_usage(self, prompt: int, completion: int, cache_hit: int = 0) -> None:
        """累加本轮 token，并同步打 Prometheus（含 prompt cache 命中/未命中拆分）。

        cache_hit 由调用方从 usage.prompt_tokens_details.cached_tokens 取；拿不到就传 0，
        此时全部计入"未命中"，命中率因此是下限值而不是假的 100%。
        """
        self.prompt_tokens += prompt
        self.completion_tokens += completion
        self.total_tokens += prompt + completion
        self.prompt_cache_hit_tokens += cache_hit
        record_token_usage(self.model_name, prompt, completion, cache_hit)

    @property
    def first_response_time_ms(self) -> int:
        return self._first_response_time_ms

    def try_set_first_response_time(self, elapsed_ms: int) -> bool:
        """CAS：仅当首字响应时间尚未设置时写入。返回 True 表示本次调用成功设置。"""
        with self._lock:
            if self._first_response_time_ms == 0:
                self._first_response_time_ms = elapsed_ms
                return True
            return False

    def mark_degraded(self, reason: str) -> None:
        """标记本轮走的是降级路径（答案不是正常链路产出）。

        幂等：同一 reason 重复标记只记一次。调用方同时负责打
        DEGRADATION_TOTAL{reason} 与给用户可见说明，本方法只记运行时状态。
        """
        with self._lock:
            self.degraded = True
            if reason not in self.degradation_reasons:
                self.degradation_reasons.append(reason)

    def cancel(self) -> None:
        """触发取消"""
        self.cancelled = True
        if self._cancel_event:
            self._cancel_event.set()
        self.cancel_background_tasks()

    @property
    def is_cancelled(self) -> bool:
        return bool(self.cancelled or (self._cancel_event and self._cancel_event.is_set()))

    @property
    def cancel_event(self) -> asyncio.Event:
        if not self._cancel_event:
            self._cancel_event = asyncio.Event()
        return self._cancel_event


class ChatRuntimeRegistry:
    """
    进程内任务注册表（内存级，进程重启后清空）。
    Redis 锁是集群级保护，本注册表是进程内二次防护。
    """

    _registry: dict[str, ChatTaskInfo] = {}

    @classmethod
    def register(cls, task: ChatTaskInfo) -> bool:
        if task.conversation_id in cls._registry:
            return False
        cls._registry[task.conversation_id] = task
        return True

    @classmethod
    def unregister(cls, conversation_id: str, task: ChatTaskInfo | None = None) -> None:
        if task is not None:
            existing = cls._registry.get(conversation_id)
            if existing is not task:
                return
        cls._registry.pop(conversation_id, None)

    @classmethod
    def get(cls, conversation_id: str) -> ChatTaskInfo | None:
        return cls._registry.get(conversation_id)

    @classmethod
    def replace(cls, task: ChatTaskInfo) -> bool:
        old = cls._registry.get(task.conversation_id)
        if old is not None:
            old.cancel()
        cls._registry[task.conversation_id] = task
        return True

    @classmethod
    def cancel(cls, conversation_id: str) -> bool:
        """
        发送取消信号（供 /api/chat/stop 调用）。
        返回 True 表示找到并取消，False 表示未找到活跃任务。
        """
        task = cls._registry.get(conversation_id)
        if task:
            task.cancel()
            return True
        return False

    @classmethod
    def is_running(cls, conversation_id: str) -> bool:
        """仅本进程视角的运行判定（保留原语义，供单进程内部快速路径使用）。"""
        return conversation_id in cls._registry

    @classmethod
    async def is_running_cluster(cls, conversation_id: str, tenant_id: str | None = None) -> bool:
        """跨 worker 的运行判定：本地注册表命中，或集群内该会话租约仍存在。

        多 worker 部署下 /api/chat 请求可能被路由到任意 worker，仅查本地注册表
        会把「正在别的 worker 上生成」误判为未运行（状态查询、会话列表 running
        标记随之失真）。租约键由 BusinessChatService 在整段生成期间持有，
        可作为集群级权威信号。
        """
        if cls.is_running(conversation_id):
            return True
        from app.infra.redis_lease import conversation_lease_exists

        if tenant_id:
            return await conversation_lease_exists(conversation_id, tenant_id)
        return await conversation_lease_exists(conversation_id)

    @classmethod
    async def running_ids_cluster(cls, tenant_id: str | None = None) -> set[str]:
        """集群内活跃会话 ID 集合 = 本地注册表 ∪ Redis 租约键。

        供会话列表等「一次查询批量判定」的场景使用，避免逐条打 Redis。
        """
        from app.infra.redis_lease import active_conversation_ids

        if tenant_id:
            active = await active_conversation_ids(tenant_id)
        else:
            active = await active_conversation_ids()
        return set(cls._registry.keys()) | active

    @classmethod
    def active_count(cls) -> int:
        """本进程活跃会话数。"""
        return len([v for v in cls._registry.values() if v is not None])

    @classmethod
    async def active_count_cluster(cls) -> int:
        """集群活跃会话数（本地与 Redis 取较大值，Redis 不可用时降级为本地值）。"""
        return max(cls.active_count(), len(await cls.running_ids_cluster()))
