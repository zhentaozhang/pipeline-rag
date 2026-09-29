"""AsyncSession / Result 的共享替身。

被测仓储层只用到这几件事：`execute` 拿结果、`add` 挂对象、
`flush/commit/rollback` 计数、以及 `async with factory() as session`。
`FakeResult` 同时提供 `first / scalar / scalar_one_or_none / scalars / all / rowcount`，
因为 SQLAlchemy 的 Result 在不同调用点取不同访问器，而替身不该逼测试改断言。
"""

from __future__ import annotations

from typing import Any


class FakeResult:
    """可扮演标量结果与行集合结果的最小 Result。"""

    def __init__(self, row: Any = None, rowcount: int = 0, rows: Any = ()) -> None:
        self._row = row
        self._rows = list(rows)
        self.rowcount = rowcount

    def first(self) -> Any:
        return self._row

    def scalar(self) -> Any:
        return self._row

    def scalar_one_or_none(self) -> Any:
        return self._row

    def scalars(self) -> FakeResult:
        return self

    def all(self) -> list[Any]:
        return list(self._rows)

    def __iter__(self) -> Any:
        return iter(self._rows)


class FakeSession:
    """记录调用、按队列回放结果的 AsyncSession。

    Args:
        execute_results: `execute` 依次返回的结果；空了就返回 `FakeResult(rowcount, rows)`。
        commit_error: 非 None 时 `commit` 抛出，用于断言事务失败路径。
    """

    def __init__(
        self,
        execute_results: list[Any] | None = None,
        *,
        row: Any = None,
        rowcount: int = 0,
        rows: Any = (),
        commit_error: Exception | None = None,
    ) -> None:
        self._queue = list(execute_results or [])
        self._row = row
        self._rows = rows
        self.rowcount = rowcount
        self.commit_error = commit_error
        self.executed: list[Any] = []
        self.added: list[Any] = []
        self.commits = 0
        self.rollbacks = 0
        self.flushes = 0

    async def execute(self, stmt: Any, *args: Any, **kwargs: Any) -> Any:
        self.executed.append(stmt)
        if self._queue:
            return self._queue.pop(0)
        return FakeResult(self._row, self.rowcount, self._rows)

    async def scalar(self, stmt: Any) -> Any:
        self.executed.append(stmt)
        return self._row

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        self.flushes += 1

    async def commit(self) -> None:
        if self.commit_error is not None:
            raise self.commit_error
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1

    async def __aenter__(self) -> FakeSession:
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False
