"""Tracer 的共享替身。

被测代码只通过 `record_generation(name, **kwargs)` 接触 Tracer，
因此这里只实现该方法并记录调用，其余方法刻意不提供——
"tracer 没有该方法时必须静默跳过"这条降级路径由测试内的 `NoRecordTracer` 覆盖。
"""

from __future__ import annotations

from typing import Any


class FakeTracer:
    """记录 `record_generation` 调用的最小 Tracer。"""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def record_generation(self, name: str, **kwargs: Any) -> None:
        self.calls.append({"name": name, **kwargs})
