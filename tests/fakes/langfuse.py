"""Langfuse 客户端的共享替身。

Langfuse SDK 的形状是 `client.start_observation(...) -> observation`，
observation 上再有 `update/end/score`，且 `start_observation` 可以层层嵌套。
`FakeRecordingClient` 用 `(方法名, 参数)` 元组记录全部调用，
`FakeObservation` 递归产生子 observation，用于断言 span 树形状。
"""

from __future__ import annotations

from typing import Any


class FakeObservation:
    """Langfuse observation：记录调用并递归产生子节点。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.children: list[FakeObservation] = []

    def start_observation(self, **kwargs: Any) -> FakeObservation:
        self.calls.append(("start_observation", kwargs))
        child = FakeObservation()
        self.children.append(child)
        return child

    def end(self, **kwargs: Any) -> None:
        self.calls.append(("end", kwargs))

    def update(self, **kwargs: Any) -> None:
        self.calls.append(("update", kwargs))

    def score(self, **kwargs: Any) -> None:
        self.calls.append(("score", kwargs))


class FakeRecordingClient:
    """顶层 Langfuse client：`start_observation` 返回 `FakeObservation`。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.obs = FakeObservation()

    def start_observation(self, **kwargs: Any) -> FakeObservation:
        self.calls.append(("start_observation", kwargs))
        return self.obs

    def flush(self) -> None:
        self.calls.append(("flush", {}))
