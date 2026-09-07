"""app/infra/body_limit.py 测试。

两条路径都要覆盖：有 Content-Length（快速拒绝，不读 body）和 chunked（边读边计数）。
这条中间件是防 10GB POST 打挂容器的唯一一道闸，不能只靠"看起来对"。

另外专门覆盖一个真实踩过的坑：`BaseHTTPMiddleware` 会把读取 body 时抛的异常
包成 `ExceptionGroup`，`except _BodyTooLarge` 匹配不到 → chunked 超限变 500。
"""

from __future__ import annotations

import json

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.testclient import TestClient

from app.infra.body_limit import BodyLimitMiddleware, _BodyTooLarge, _current_limit

_LIMIT = 1024


def _build_app(limit: int = _LIMIT, *, wrap_with_base_http: bool = False) -> TestClient:
    async def echo(request: Request) -> JSONResponse:
        body = await request.body()
        return JSONResponse({"size": len(body)})

    app = FastAPI()
    app.post("/echo")(echo)

    if wrap_with_base_http:

        async def passthrough(request: Request, call_next):
            return await call_next(request)

        # 模拟生产环境：本项目 identity / rate_limit / otel 都是 BaseHTTPMiddleware。
        app.add_middleware(BaseHTTPMiddleware, dispatch=passthrough)

    app.add_middleware(BodyLimitMiddleware, limit_resolver=lambda: limit)
    return TestClient(app)


@pytest.fixture
def client() -> TestClient:
    return _build_app()


class TestContentLength:
    def test_small_body_passes(self, client):
        resp = client.post("/echo", content=b"x" * 100)
        assert resp.status_code == 200
        assert resp.json()["size"] == 100

    def test_body_at_limit_passes(self, client):
        assert client.post("/echo", content=b"x" * _LIMIT).status_code == 200

    def test_body_over_limit_rejected(self, client):
        resp = client.post("/echo", content=b"x" * (_LIMIT + 1))
        assert resp.status_code == 413
        body = resp.json()
        assert body["code"] == -413
        assert str(_LIMIT) in body["message"]
        assert body["data"] is None

    def test_invalid_content_length_rejected(self, client):
        # Content-Length 无法解析时不能"当作没提供"然后放行。
        resp = client.post("/echo", content=b"x", headers={"content-length": "not-a-number"})
        assert resp.status_code == 413

    def test_rejection_is_json_envelope(self, client):
        resp = client.post("/echo", content=b"x" * (_LIMIT + 1))
        assert resp.headers["content-type"].startswith("application/json")
        assert set(json.loads(resp.text)) == {"code", "data", "message"}


class TestStreaming:
    def test_chunked_body_over_limit(self, client):
        def gen():
            for _ in range(8):
                yield b"x" * 512  # 累计 4096 > 1024

        resp = client.post("/echo", content=gen())
        assert resp.status_code == 413
        assert resp.json()["code"] == -413

    def test_chunked_body_under_limit(self, client):
        def gen():
            yield b"x" * 100
            yield b"y" * 100

        resp = client.post("/echo", content=gen())
        assert resp.status_code == 200
        assert resp.json()["size"] == 200

    def test_chunked_over_limit_through_base_http_middleware(self):
        """回归：内层存在 BaseHTTPMiddleware 时必须仍返回 413 而不是 500。

        修复前 `except _BodyTooLarge` 匹配不到被包进 ExceptionGroup 的异常。
        """
        client = _build_app(wrap_with_base_http=True)

        def gen():
            for _ in range(8):
                yield b"x" * 512

        resp = client.post("/echo", content=gen())
        assert resp.status_code == 413, resp.text[:200]
        assert resp.json()["code"] == -413


class TestDisabled:
    def test_zero_limit_disables_check(self):
        client = _build_app(limit=0)
        assert client.post("/echo", content=b"x" * (10 * _LIMIT)).status_code == 200

    def test_negative_limit_disables_check(self):
        client = _build_app(limit=-1)
        assert client.post("/echo", content=b"x" * (10 * _LIMIT)).status_code == 200


class TestNonHttpScope:
    def test_lifespan_passes_through(self):
        """非 http scope 必须直接透传，否则 lifespan 会挂。"""
        seen: list[str] = []

        async def inner(scope, receive, send):
            seen.append(scope["type"])

        import asyncio

        middleware = BodyLimitMiddleware(inner, limit_resolver=lambda: _LIMIT)
        asyncio.run(middleware({"type": "lifespan"}, None, None))
        assert seen == ["lifespan"]


class TestHelpers:
    def test_find_body_too_large_unwraps_group(self):
        from app.infra.body_limit import _find_body_too_large

        exc = ExceptionGroup("boom", [_BodyTooLarge(10)])
        found = _find_body_too_large(exc)
        assert isinstance(found, _BodyTooLarge)
        assert found.limit == 10

    def test_find_returns_none_for_unrelated(self):
        from app.infra.body_limit import _find_body_too_large

        assert _find_body_too_large(ValueError("x")) is None

    def test_config_fallback_is_64mb(self, monkeypatch):
        def boom():
            raise RuntimeError("settings broken")

        monkeypatch.setattr("app.config.get_settings", boom)
        assert _current_limit() == 64 * 1024 * 1024

    def test_reads_configured_value(self):
        from app.config import get_settings

        assert _current_limit() == int(get_settings().app.max_request_body_bytes)
