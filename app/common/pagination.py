"""分页参数归一化：normalize_page 做钳制与容错，total_pages 做除法保护。

API 层只负责调用，不再各自决定上限；六处各写一遍的三种病见
docs/engineering-notes.md「app/common/pagination.py」。
"""

from __future__ import annotations

from typing import Any

DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 100


class PageParams:
    """归一化后的分页参数（不可变的轻量值对象）。

    不继承 BaseModel：它由 `normalize_page()` 从各种既有的请求模型里取字段构造，
    本身不需要校验/序列化能力。
    """

    __slots__ = ("page_no", "page_size")

    def __init__(self, page_no: int, page_size: int) -> None:
        self.page_no = page_no
        self.page_size = page_size

    @property
    def offset(self) -> int:
        return (self.page_no - 1) * self.page_size

    def __repr__(self) -> str:
        return f"PageParams(page_no={self.page_no}, page_size={self.page_size})"

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, PageParams):
            return NotImplemented
        return (self.page_no, self.page_size) == (other.page_no, other.page_size)


def _to_positive_int(value: Any, default: int) -> int:
    """把任意来源的页码/页长转成正整数，非法值回退到默认。

    接受 int、数字字符串（含带空白的）以及 None。刻意**不抛异常**：
    分页参数是展示层参数，非法值退化成第一页比 500 更符合预期；真正需要
    严格校验的接口应在 Pydantic 模型上用 `ge=1`（那样会得到 422）。
    """
    if value is None or isinstance(value, bool):
        return default
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def normalize_page(
    page_no: Any = None,
    page_size: Any = None,
    *,
    default_size: int = DEFAULT_PAGE_SIZE,
    max_size: int = MAX_PAGE_SIZE,
) -> PageParams:
    """归一化分页参数：页码至少 1，页长落在 `[1, max_size]`。"""
    page = _to_positive_int(page_no, 1)
    size = _to_positive_int(page_size, default_size)
    return PageParams(page_no=page, page_size=min(size, max_size))


def total_pages(total: int | None, page_size: int) -> int:
    """总页数（向上取整）。`page_size <= 0` 时返回 0 而不是除零。"""
    if not total or total <= 0 or page_size <= 0:
        return 0
    return (int(total) + page_size - 1) // page_size
