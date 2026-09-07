"""ES 超时接线：connect / socket 两条线都要真正下发到 httpx。

原状：`ES_CONNECT_TIMEOUT_MS` 接了，`ES_SOCKET_TIMEOUT_MS` 声明了却零读取
（`app/infra/es.py` 只把 connect 值传给 `request_timeout`，一个 float 只能
表达一条线）。运维调大 socket 超时想容忍慢查询，完全不生效。

这里的用例不 mock 掉 elasticsearch：直接构造真实 `AsyncElasticsearch`，
从 `_request_timeout` 与节点的 httpx 客户端两处验证 —— 只看我们自己的
调用参数会让「传了个 SDK 不认的对象」这种错漏过去。
"""

from __future__ import annotations

import contextlib

import httpx
from elastic_transport._node._http_httpx import HttpxAsyncHttpNode
from elasticsearch import AsyncElasticsearch

from app.common.net import normalize_no_proxy_env
from app.infra import es as es_module

# 本机 no_proxy 含 "[::1]"（httpx 解析成 Invalid port），先归一化再构造客户端
normalize_no_proxy_env()


def _build(**timeouts: int) -> AsyncElasticsearch:
    """复刻 init_es 的客户端构造参数，只换超时值，避免起真连接。"""
    connect = timeouts["connect_ms"] / 1000.0
    socket = timeouts["socket_ms"] / 1000.0
    request_timeout = httpx.Timeout(connect=connect, read=socket, write=socket, pool=connect)
    return AsyncElasticsearch(
        node_class=HttpxAsyncHttpNode,
        hosts=["http://localhost:9299"],
        request_timeout=request_timeout,
        max_retries=0,
    )


class TestTimeoutShape:
    def test_connect_and_socket_are_independent(self):
        """两条超时线不同值时都要保留：这是本修复的全部意义"""
        client = _build(connect_ms=3000, socket_ms=30000)
        timeout = client._request_timeout
        assert isinstance(timeout, httpx.Timeout)
        assert timeout.connect == 3.0
        assert timeout.read == 30.0
        assert timeout.write == 30.0
        # pool 跟随 connect：等连接池槽位等价于等 TCP 握手
        assert timeout.pool == 3.0

    def test_socket_timeout_is_not_ignored(self):
        """socket 改成 5000 → 15000 时必须反映到 read，不是恒等于 connect"""
        a = _build(connect_ms=2000, socket_ms=5000)._request_timeout
        b = _build(connect_ms=2000, socket_ms=15000)._request_timeout
        assert a.read == 5.0
        assert b.read == 15.0
        assert a.connect == b.connect == 2.0

    def test_equal_timeouts_still_yield_timeout_object(self):
        timeout = _build(connect_ms=4000, socket_ms=4000)._request_timeout
        assert isinstance(timeout, httpx.Timeout)
        assert timeout.connect == timeout.read == 4.0


class TestPerRequestPropagation:
    async def test_request_timeout_reaches_perform_request(self):
        """SDK 把 Timeout 存进 _request_timeout，逐请求透传；这里验证那一跳。

        节点级 httpx 客户端默认 timeout 是 10.0 兜底值——如果没有逐请求透传，
        我们的配置就会被它静默覆盖（实测确认过这一点，故有此用例）。
        """
        client = _build(connect_ms=3000, socket_ms=8000)
        seen: list[object] = []
        node = next(iter(client.transport.node_pool.all()))
        original = node.perform_request

        async def _spy(method, target, body=None, headers=None, request_timeout=None):
            seen.append(request_timeout)
            return (
                await original(method, target, body, headers, request_timeout)
                if request_timeout is not None
                else await original(method, target, body, headers)
            )

        node.perform_request = _spy  # type: ignore[method-assign]
        try:
            # 9299 没服务在听；这里只关心 perform_request 收到了什么超时对象，
            # 具体异常类型由 elastic_transport 决定（ConnectionError/TimeoutError），
            # 不当断言对象。
            with contextlib.suppress(Exception):
                await client.info()
        finally:
            node.perform_request = original  # type: ignore[method-assign]
            await client.close()

        assert seen, "perform_request 未被调用，用例失效"
        passed = seen[0]
        assert isinstance(passed, httpx.Timeout)
        assert passed.connect == 3.0
        assert passed.read == 8.0


class TestSettingsWiring:
    def test_init_es_reads_both_settings(self, monkeypatch):
        """锁住 init_es 真的读了两个字段（而不是只读 connect）。"""
        captured: dict[str, object] = {}

        class _FakeES:
            def __init__(self, **kwargs):
                captured.update(kwargs)

            async def info(self):
                return {"version": {"number": "8.0.0"}}

            async def close(self):
                return None

        fake_settings = type(
            "S",
            (),
            {
                "es": type(
                    "E",
                    (),
                    {
                        "connect_timeout_ms": 2500,
                        "socket_timeout_ms": 12000,
                        "base_url": "http://localhost:9299",
                        "user": "",
                        "password": "",
                        "max_retries": 1,
                    },
                )(),
            },
        )()

        async def _noop(*a, **k):
            return None

        monkeypatch.setattr(es_module, "settings", fake_settings)
        monkeypatch.setattr(es_module, "AsyncElasticsearch", _FakeES)
        monkeypatch.setattr(es_module, "_ensure_chunk_index", _noop)

        # init_es() 会写 `global _es`，monkeypatch 管不到这种模块级副作用。
        # 不还原的话，后续任何走 KeywordRetrievalChannel 的测试都会拿到这个没有
        # .search() 的假客户端：ES 调用抛 AttributeError，被 keyword 通道的
        # except 吞掉后降级成"异常已降级"注记，而正常路径是 get_es() 抛
        # RuntimeError 产生的"检索失败或超时"注记——两者的注记文本与条数都不同，
        # 表现为测试顺序相关的偶发失败（曾把 test_engine 的 notes 从 4 条压到 2 条）。
        original_es = es_module._es
        import asyncio

        try:
            asyncio.run(_run_init(es_module))

            timeout = captured["request_timeout"]
            assert isinstance(timeout, httpx.Timeout)
            assert timeout.connect == 2.5, "connect_timeout_ms 未接线"
            assert timeout.read == 12.0, "socket_timeout_ms 未接线"
        finally:
            es_module._es = original_es


async def _run_init(module) -> None:
    """init_es 之后还会连 ES 建索引；只跑到客户端构造就中断。"""
    with contextlib.suppress(Exception):
        await module.init_es()
