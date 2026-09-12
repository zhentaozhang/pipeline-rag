"""Pipeline RAG Python — FastAPI 应用入口。

这里只做三件事：进程级日志配置、网络环境归一化、暴露 `app` 实例。
启动顺序、中间件与路由组装分别在 `app.bootstrap.lifespan` 与
`app.bootstrap.app_factory`。
"""

from app.bootstrap import configure_logging, create_app, lifespan

configure_logging()

# 必须在构造任何 httpx / AsyncOpenAI 客户端之前执行：NO_PROXY 里的方括号 IPv6（[::1]）
# 会让 httpx 在客户端构造期抛 `InvalidURL: Invalid port: ':1]'`，表现为"应用起不来"。
# 实测见 tests/unit/app/common/test_net_env.py。
from app.common.net import normalize_no_proxy_env  # noqa: E402

normalize_no_proxy_env()

__all__ = ["app", "create_app", "lifespan"]


# 供 uvicorn / fastapi dev 使用的应用实例
app = create_app()
