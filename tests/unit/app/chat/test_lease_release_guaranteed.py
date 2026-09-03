"""P0-2 回归：finalize 收尾必须保证租约释放与运行时注销，失败路径同样如此。

现状缺陷（docs/backend-pipeline-audit.md 0.1#2）：
- app/chat/service_finalizer.py:119 archive_store.get_session_title(...) 与
  :159 task.tracer.flush() 裸露在 try 之外；
- :252-254 的 ChatRuntimeRegistry.unregister + lease_mgr.release 不在 finally 内。
=> 上述任一操作抛错，租约永不释放，_renew_loop 会永久续期，会话此后一直
   "该会话当前正在执行中"，只能等进程重启。
"""

import pytest

from app.chat.service_finalizer import finalize_stream
from app.chat.task_info import ChatRuntimeRegistry, ChatTaskInfo
from tests.fakes import FakeTracer


class _FlushFailingTracer(FakeTracer):
    def __init__(self, error: Exception) -> None:
        super().__init__()
        self.error = error

    def flush(self) -> None:
        raise self.error


class FakeLease:
    def __init__(self) -> None:
        self.released = 0

    async def release(self) -> None:
        self.released += 1


class FakeArchiveStore:
    def __init__(self, title_error: Exception | None = None) -> None:
        self.title_error = title_error
        self.completed = 0

    async def complete_exchange(self, **kwargs) -> None:
        self.completed += 1

    async def get_session_title(self, conversation_id: str):
        if self.title_error is not None:
            raise self.title_error
        return "原标题"


class FakeMemoryService:
    async def save(self, **kwargs) -> None:
        return None


class FakeDB:
    def __init__(self) -> None:
        self.added = []
        self.commits = 0

    def add(self, obj) -> None:
        self.added.append(obj)

    async def commit(self) -> None:
        self.commits += 1


class _State:
    def __init__(self, answer: str = "答案是 X", failed: bool = False) -> None:
        self.full_answer = [answer] if answer else []
        self.collected_references: list[dict] = []
        self.collected_recommendations: list[str] = []
        self.turn_failed = failed
        self.turn_stopped = False
        self.last_error_message = ""


def _task(conversation_id: str = "conv-lease-1") -> ChatTaskInfo:
    task = ChatTaskInfo(
        conversation_id=conversation_id,
        question="问题",
        chat_mode="auto",
        current_date="2026-01-01",
        current_date_text="2026年1月1日",
        user_key=None,
        plan=None,
    )
    task.exchange_id = 1
    return task


async def _run_finalize(task, archive_store, lease, tracer=None):
    task.tracer = tracer
    db = FakeDB()
    await finalize_stream(
        db=db,
        task=task,
        plan=None,
        question="问题",
        conversation_id=task.conversation_id,
        temp_exchange_id=1,
        state=_State(),
        acquired=True,
        lease_mgr=lease,
        memory_service=FakeMemoryService(),
        archive_store=archive_store,
        session=None,
    )
    return db


@pytest.mark.asyncio
async def test_finalize_releases_lease_when_title_lookup_fails(monkeypatch):
    """标题查询抛错（DB 抖动）不得吞掉 release/unregister。"""
    monkeypatch.setattr("app.chat.service_finalizer.bus.emit", _noop_emit)
    task = _task("conv-lease-title-fail")
    lease = FakeLease()
    store = FakeArchiveStore(title_error=RuntimeError("db down"))

    await _run_finalize(task, store, lease)

    assert lease.released == 1, "标题查询失败后租约必须仍然释放"
    assert ChatRuntimeRegistry.get("conv-lease-title-fail") is None, "任务必须已注销"


@pytest.mark.asyncio
async def test_finalize_releases_lease_when_tracer_flush_fails(monkeypatch):
    """trace 落库失败不得阻塞租约释放。"""
    monkeypatch.setattr("app.chat.service_finalizer.bus.emit", _noop_emit)
    task = _task("conv-lease-flush-fail")
    lease = FakeLease()
    store = FakeArchiveStore()
    tracer = _FlushFailingTracer(RuntimeError("langfuse down"))

    await _run_finalize(task, store, lease, tracer=tracer)
    assert lease.released == 1
    assert ChatRuntimeRegistry.get("conv-lease-flush-fail") is None


@pytest.mark.asyncio
async def test_finalize_releases_lease_on_success(monkeypatch):
    monkeypatch.setattr("app.chat.service_finalizer.bus.emit", _noop_emit)
    task = _task("conv-lease-ok")
    lease = FakeLease()
    await _run_finalize(task, FakeArchiveStore(), lease)
    assert lease.released == 1


@pytest.mark.asyncio
async def test_redis_lease_release_is_idempotent(monkeypatch):
    """release 可能被 finalize 与 stream 兜底各调一次，必须只生效一次。"""
    from app.infra import redis_lease as mod

    calls = {"eval": 0}

    class _FakeRedis:
        async def eval(self, *args, **kwargs):
            calls["eval"] += 1
            return 1

    monkeypatch.setattr(mod, "get_redis", lambda: _FakeRedis())
    mgr = mod.RedisLeaseManager("conv-idem")
    await mgr.release()
    await mgr.release()
    assert calls["eval"] == 1, "重复 release 不应二次操作 Redis"


async def _noop_emit(event) -> None:
    return None
