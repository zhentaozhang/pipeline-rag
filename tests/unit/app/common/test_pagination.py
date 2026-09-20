"""app/common/pagination.py 测试。

重点钉住两件事：非法输入不抛异常（历史实现各自 `int()` 会 500），以及
`pageSize` 必须有上界（历史上 `LIMIT 100000` 进过生产）。
"""

from __future__ import annotations

import pytest

from app.common.pagination import (
    DEFAULT_PAGE_SIZE,
    MAX_PAGE_SIZE,
    PageParams,
    normalize_page,
    total_pages,
)


class TestPageParams:
    def test_offset(self):
        assert PageParams(1, 20).offset == 0
        assert PageParams(3, 20).offset == 40

    def test_equality(self):
        assert PageParams(2, 10) == PageParams(2, 10)
        assert PageParams(2, 10) != PageParams(2, 11)

    def test_repr(self):
        assert "page_no=2" in repr(PageParams(2, 10))


class TestNormalizePage:
    def test_defaults(self):
        page = normalize_page()
        assert (page.page_no, page.page_size) == (1, DEFAULT_PAGE_SIZE)

    def test_passes_through_valid(self):
        page = normalize_page(3, 50)
        assert (page.page_no, page.page_size) == (3, 50)

    @pytest.mark.parametrize("bad", [0, -1, -100])
    def test_page_no_floor(self, bad):
        assert normalize_page(bad, 20).page_no == 1

    @pytest.mark.parametrize("bad", [0, -1, -100])
    def test_page_size_floor(self, bad):
        assert normalize_page(1, bad).page_size >= 1

    def test_page_size_has_upper_bound(self):
        # 这里有历史：某端点没限制 pageSize，客户端传了 100000。
        assert normalize_page(1, 100000).page_size == MAX_PAGE_SIZE
        assert normalize_page(1, MAX_PAGE_SIZE + 1).page_size == MAX_PAGE_SIZE

    def test_accepts_numeric_strings(self):
        page = normalize_page("2", "15")
        assert (page.page_no, page.page_size) == (2, 15)

    @pytest.mark.parametrize("bad", ["abc", "", " ", None, [], {}, object()])
    def test_non_numeric_falls_back_without_raising(self, bad):
        page = normalize_page(bad, bad)
        assert page.page_no == 1
        assert page.page_size == DEFAULT_PAGE_SIZE

    @pytest.mark.parametrize("bad", [True, False])
    def test_bool_is_not_a_number(self, bad):
        # bool 是 int 的子类，直接 int(True) 会得到 1，语义上不该当页码。
        page = normalize_page(bad, bad)
        assert page.page_no == 1
        assert page.page_size == DEFAULT_PAGE_SIZE

    def test_custom_bounds(self):
        page = normalize_page(1, 500, default_size=10, max_size=50)
        assert page.page_size == 50

    def test_float_truncates_or_falls_back(self):
        # 只约定"不抛异常且落在合法区间"，具体取整策略不作为契约。
        page = normalize_page(2.7, 20.9)
        assert page.page_no >= 1
        assert 1 <= page.page_size <= MAX_PAGE_SIZE


class TestTotalPages:
    def test_rounds_up(self):
        assert total_pages(41, 20) == 3
        assert total_pages(40, 20) == 2

    @pytest.mark.parametrize("total", [0, None, -5])
    def test_empty(self, total):
        assert total_pages(total, 20) == 0

    @pytest.mark.parametrize("size", [0, -1])
    def test_invalid_page_size(self, size):
        assert total_pages(100, size) == 0
