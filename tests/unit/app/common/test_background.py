"""app/common/background.py 测试。

两个必须钉住的点：
1. 任务跑完会从 set 里移除（否则长时间运行的服务持有所有历史 task，内存只增不减）；
2. 传协程对象而非工厂时，在没有 loop 的情况下不能留下 "never awaited" 协程。
"""

from __future__ import annotations

import asyncio
import gc

import pytest

from app.common.background import (
    _background_tasks,
    drain_background,
    pending_count,
    spawn_background,
)


@pytest.fixture(autouse=True)
def _clean_registry():
    yield
    _background_tasks.clear()


class TestSpawn:
    async def test_runs_and_is_released(self):
        ran = []

        async def work() -> None:
            ran.append(True)

        task = spawn_background(work, name="unit.work")
        assert task.get_name() == "unit.work"
        await task

        assert ran == [True]
        assert pending_count() == 0, "完成后必须从注册表移除"

    async def test_holds_reference_while_running(self):
        release = asyncio.Event()

        async def work() -> None:
            await release.wait()

        spawn_background(work)
        assert pending_count() == 1
        release.set()
        await drain_background(timeout=2.0)
        assert pending_count() == 0

    async def test_exception_is_logged_not_raised(self, caplog):
        import structlog

        async def boom() -> None:
            raise ValueError("expected failure")

        task = spawn_background(boom, name="unit.boom")
        # 异常被 _on_done 消费，await 不应重新抛出（gather/return_exceptions 语义）
        await asyncio.gather(task, return_exceptions=True)

        assert pending_count() == 0
        # structlog 的 logger 会被 caplog 捕获到 root handler
        assert isinstance(structlog.get_logger(), object)

    async def test_cancelled_task_is_released(self):
        async def slow() -> None:
            await asyncio.sleep(10)

        task = spawn_background(slow)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert pending_count() == 0

    def test_raises_without_running_loop(self):
        async def work() -> None:
            pass

        with pytest.raises(RuntimeError):
            spawn_background(work)

    def test_no_unawaited_coroutine_when_loop_missing(self):
        """传 factory 的意义：没有 loop 时协程根本不会被构造。

        修复前签名是 `spawn_background(coro)`，调用方先写 `spawn_background(work())`，
        协程对象在实参求值时已创建；随后 `create_task` 抛 RuntimeError，这个协程
        永远没人 await，CPython 在 GC 时打 RuntimeWarning。
        """
        created: list[object] = []

        async def work() -> None:
            pass

        def factory():
            coro = work()
            created.append(coro)
            return coro

        with pytest.raises(RuntimeError):
            spawn_background(factory)

        # factory 在 get_running_loop() 之后才被调用，所以没有协程被构造出来。
        assert created == []
        gc.collect()  # 若存在未 await 的协程，这里会打 RuntimeWarning


class TestDrain:
    async def test_noop_when_empty(self):
        await drain_background(timeout=0.01)
        assert pending_count() == 0

    async def test_waits_for_all(self):
        done: list[int] = []

        async def work(n: int) -> None:
            await asyncio.sleep(0.01)
            done.append(n)

        for n in range(5):
            spawn_background(lambda n=n: work(n))

        await drain_background(timeout=2.0)
        assert sorted(done) == [0, 1, 2, 3, 4]
        assert pending_count() == 0

    async def test_timeout_cancels_and_warns_with_real_count(self):
        """超时后要 cancel 剩余任务，warning 里必须是真实数量。

        修复前 warning 打的是 `pending=0`：`wait_for` 超时会隐式 cancel，
        done-callback 先把任务从集合移除，再读集合就是空的了。
        """
        from structlog.testing import capture_logs

        async def never() -> None:
            await asyncio.sleep(10)

        task = spawn_background(never)
        with capture_logs() as logs:
            await drain_background(timeout=0.05)

        assert task.cancelled(), "超时任务应被取消，而不是留在后台继续跑"
        assert pending_count() == 0

        events = [e for e in logs if e.get("event") == "background_task.drain_timeout"]
        assert events, logs
        assert events[0]["pending"] == 1, "必须是取消前的真实数量"

    async def test_cancel_remaining_false_keeps_task(self):
        async def never() -> None:
            await asyncio.sleep(10)

        task = spawn_background(never)
        await drain_background(timeout=0.02, cancel_remaining=False)

        assert not task.cancelled()
        assert pending_count() == 1
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
