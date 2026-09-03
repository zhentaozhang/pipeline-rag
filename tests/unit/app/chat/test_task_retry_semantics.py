"""P0-6 回归：celery 任务的 max_retries 必须真正生效。

现状缺陷（docs/backend-pipeline-audit.md 0.1#6）：
- app/chat/tasks.py:12/58/248 声明了 max_retries，但函数体只 raise，
  从不 self.retry => 失败即永久停在旧状态，没有任何重试。
"""

import pytest

from app.chat import tasks as chat_tasks


class _RetryRaised(Exception):
    pass


@pytest.fixture
def retry_spy(monkeypatch):
    """把真实 Task 实例的 retry() 换成记录器（Task.run 已绑定 self）。"""
    calls: list = []

    def _retry(exc=None, **kwargs):
        calls.append({"exc": exc, **kwargs})
        raise _RetryRaised(str(exc))

    monkeypatch.setattr(chat_tasks.task_compact_conversation_memory, "retry", _retry)
    monkeypatch.setattr(chat_tasks.task_extract_user_facts, "retry", _retry)
    monkeypatch.setattr(chat_tasks.task_evaluate_dataset_item, "retry", _retry)
    return calls


@pytest.fixture
def patched_env(monkeypatch):
    from app.config import get_settings

    s = get_settings()
    monkeypatch.setattr(s.memory, "enabled", True)
    monkeypatch.setattr(s.fact_memory, "enabled", True)
    monkeypatch.setattr(chat_tasks, "run_async", _raise_sync)


def _raise_sync(coro):
    # 显式关闭未 await 的协程，避免 RuntimeWarning 干扰断言
    coro.close()
    raise RuntimeError("redis down")


def test_compress_task_retries_on_failure(patched_env, retry_spy):
    with pytest.raises(_RetryRaised):
        chat_tasks.task_compact_conversation_memory.run("conv-1")
    assert len(retry_spy) == 1, "失败必须经由 self.retry 重试，而不是直接 raise 结束"


def test_extract_facts_task_retries_on_failure(patched_env, retry_spy):
    with pytest.raises(_RetryRaised):
        chat_tasks.task_extract_user_facts.run("conv-1", "问", "答", 1)
    assert len(retry_spy) == 1
