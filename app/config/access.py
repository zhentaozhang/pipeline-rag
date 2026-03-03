"""配置读取的单一真源入口。

为什么需要它：业务代码里大量 `getattr(settings.rag, "xxx", 20)` 的写法有两个毛病 ——
默认值是**第二份真源**（config 写 8、这里写 20，谁生效取决于对象有没有该属性），
历史上已经漂移过（parent_rerank_top_n 8 vs 20、parent_rerank_enabled True vs False）。

`cfg()` 只做一件事：优先读实例上的值，实例缺该属性时回落到 **Settings 类声明里的
默认值**，而不是调用方随手写的字面量。生产路径上 Settings 一定齐全，不触发回落；
测试里那些只声明了部分字段的 `SimpleNamespace` stub 也不会因此炸。
"""

from __future__ import annotations

from typing import Any


def cfg(settings: Any, group: str, field: str) -> Any:
    """读 `settings.<group>.<field>`，缺失时回落到真实 Settings 的字段默认值。

    Args:
        settings: 可能是 Settings 实例，也可能是测试为单点覆盖构造的最小 stub。
        group: 配置分组名（如 "rag" / "chunk" / "rerank"）。
        field: 字段名，必须真实存在于该分组的 Settings 模型上（否则 AttributeError）。
    """
    group_obj = getattr(settings, group, None)
    if group_obj is not None and hasattr(group_obj, field):
        return getattr(group_obj, field)

    # 回落路径：取真实 Settings 上的同名字段（默认值即真源，不做第二份字面量）
    from app.config import get_settings

    return getattr(getattr(get_settings(), group), field)
