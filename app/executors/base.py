"""
统一对话执行器抽象基类
所有执行器必须实现 execute() 方法，返回 SSE 事件流。
"""

import json
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from typing import Any, ClassVar

from sqlalchemy.ext.asyncio import AsyncSession

from app.chat.task_info import ChatTaskInfo
from app.common.enums import ExecutionMode
from app.common.sse import sse_event
from app.contracts import ExecutionPlan, WorkerResult


class ConversationExecutor(ABC):
    """所有执行器必须实现的标准接口"""

    # 声明为 ClassVar：注册表通过 `cls.mode` 在类上读取，而非实例属性
    mode: ClassVar[ExecutionMode]
    # execute_structured（Worker 结构化执行）会被置为 True，
    # 供执行器区分「顶层流式输出」与「并行 Worker 内部执行」。
    _worker_execution: bool = False

    def __init__(self, db: AsyncSession | None, task: ChatTaskInfo) -> None:
        """保存 DB 会话与任务上下文。

        绝大多数执行器（RAG / Graph / Graph+Evidence / ReAct Agent）只需要这两个
        字段，此前四个子类各写了一份逐字节相同的 `__init__`。不依赖 DB 的两个
        （Clarification / Refusal）自己覆盖本方法。
        """
        self.db = db
        self.task = task

    def _emit(self, event_type: str, content: Any = None) -> str:
        task = getattr(self, "task", None)
        conv_id = getattr(task, "conversation_id", None) if task else None
        exch_id = getattr(task, "exchange_id", None) if task else None
        return sse_event(event_type, content, conversation_id=conv_id, exchange_id=exch_id)

    @abstractmethod
    def execute(self, plan: ExecutionPlan) -> AsyncIterator[str]:
        """执行对话任务，返回 SSE 事件流

        子类以 async def 实现（异步生成器，调用返回 AsyncGenerator）；
        基类不声明 async，使 mypy 正确识别返回 AsyncIterator。
        """

    async def execute_structured(self, plan: ExecutionPlan) -> WorkerResult:
        """执行任务并以结构化 WorkerResult 返回（默认实现：从 SSE 流提取 text）"""
        self._worker_execution = True
        text_parts: list[str] = []

        async for chunk in self.execute(plan):
            try:
                prefix = "data: "
                if not chunk.startswith(prefix):
                    continue
                data = json.loads(chunk[len(prefix) :].strip())
                event_type = data.get("type")
                if event_type in ("text", "message"):
                    content = data.get("content", "")
                    if isinstance(content, str):
                        text_parts.append(content)
            except json.JSONDecodeError:
                continue

        refs: list[dict] = []
        task = getattr(self, "task", None)
        if task is not None:
            refs = list(getattr(task, "references", []))

        return WorkerResult(
            sub_plan_id="", mode=self.mode, text="".join(text_parts), references=refs
        )
