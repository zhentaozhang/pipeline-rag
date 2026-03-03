"""
Request ID 中间件 — 为每个请求注入唯一 ID，便于日志追踪
"""

import uuid

import structlog
from starlette.requests import Request

logger = structlog.get_logger(__name__)

# 请求头里允许的最大 request id 长度。外部传入的 ID 会进日志与响应头，
# 不限制长度等于允许把任意长字符串塞进每一条日志。
_MAX_REQUEST_ID_LEN = 128


def _incoming_request_id(request: Request) -> str:
    raw = request.headers.get("X-Request-ID") or ""
    raw = raw.strip()
    if not raw or len(raw) > _MAX_REQUEST_ID_LEN:
        return uuid.uuid4().hex
    # 只允许可见 ASCII：防止把换行/控制字符注入日志行
    if not all(32 <= ord(ch) < 127 for ch in raw):
        return uuid.uuid4().hex
    return raw


async def request_id_middleware(request: Request, call_next):
    request_id = _incoming_request_id(request)

    # 用 bound_contextvars 而不是 clear_contextvars()：
    # 1. 它只在本请求的上下文里绑定 request_id / trace_id，退出 with 块时恢复原状，
    #    不会把其他中间件（OTel、业务层）已绑定的键清掉；
    # 2. 也不需要手工 unbind：contextvars 的 token 语义保证不会残留到后续请求。
    #
    # 历史实现在这里调 clear_contextvars() 且从不清理，导致两个问题：
    # 上层中间件绑定的字段被无声丢弃；后台 task 若在请求结束后创建，
    # 会继承上一个请求的 request_id，日志里出现"张冠李戴"的关联。
    with structlog.contextvars.bound_contextvars(request_id=request_id):
        request.state.request_id = request_id
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        return response
