"""请求体大小上限中间件：有 Content-Length 直接比对，chunked 上传边读边累计。

纯 ASGI 实现，需递归解包 ExceptionGroup；背景与两个实现坑见
docs/engineering-notes.md「app/infra/body_limit.py」。
"""

from __future__ import annotations

import json

import structlog

logger = structlog.get_logger(__name__)

# 413 是 HTTP 语义里最准确的响应：请求实体过大。
_STATUS_TOO_LARGE = 413


class _BodyTooLarge(Exception):
    """内部信号：请求体超过上限。"""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        super().__init__(f"request body exceeds {limit} bytes")


def _too_large_body(limit: int) -> bytes:
    return json.dumps(
        {
            "code": -413,
            "data": None,
            "message": f"请求体超过上限（{limit} 字节），请拆分或压缩后重试",
        },
        ensure_ascii=False,
    ).encode()


async def _send_too_large(send, limit: int) -> None:
    body = _too_large_body(limit)
    await send(
        {
            "type": "http.response.start",
            "status": _STATUS_TOO_LARGE,
            "headers": [
                (b"content-type", b"application/json; charset=utf-8"),
                (b"content-length", str(len(body)).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


def _find_body_too_large(exc: BaseException) -> _BodyTooLarge | None:
    """递归在 ExceptionGroup 里找 `_BodyTooLarge`。"""
    if isinstance(exc, _BodyTooLarge):
        return exc
    for sub in getattr(exc, "exceptions", ()) or ():
        found = _find_body_too_large(sub)
        if found is not None:
            return found
    return None


class BodyLimitMiddleware:
    """ASGI 中间件：请求体超过 `limit` 时返回 413。

    `limit <= 0` 表示关闭限制（不推荐，仅供测试/特殊部署）。
    `limit_resolver` 可注入，便于测试固定上限。
    """

    def __init__(self, app, *, limit_resolver=None) -> None:
        self.app = app
        self._resolve = limit_resolver or _current_limit

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        limit = self._resolve()
        if limit <= 0:
            await self.app(scope, receive, send)
            return

        headers = dict(scope.get("headers") or [])
        raw_length = headers.get(b"content-length")
        if raw_length is not None:
            try:
                declared = int(raw_length)
            except ValueError:
                logger.warning(
                    "body_limit.invalid_content_length",
                    value=raw_length[:64].decode("latin-1", "replace"),
                )
                await _send_too_large(send, limit)
                return
            if declared > limit:
                logger.warning(
                    "body_limit.rejected",
                    declared=declared,
                    limit=limit,
                    path=scope.get("path", ""),
                )
                await _send_too_large(send, limit)
                return

        received = 0
        response_started = False

        async def counting_receive():
            nonlocal received
            message = await receive()
            if message.get("type") == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    logger.warning(
                        "body_limit.rejected_stream",
                        received=received,
                        limit=limit,
                        path=scope.get("path", ""),
                    )
                    raise _BodyTooLarge(limit)
            return message

        async def guarded_send(message):
            nonlocal response_started
            if message.get("type") == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, counting_receive, guarded_send)
        except BaseException as exc:
            oversize = _find_body_too_large(exc)
            if oversize is None or response_started:
                raise
            # 路由还没开始写响应，改写为 413。
            await _send_too_large(send, oversize.limit)


def _current_limit() -> int:
    """从配置读上限；配置不可用时退回 64MB（宁可有上限，不可无上限）。"""
    try:
        from app.config import get_settings

        return int(get_settings().app.max_request_body_bytes)
    except Exception:  # pragma: no cover - 配置损坏时不该让中间件本身炸掉
        return 64 * 1024 * 1024
