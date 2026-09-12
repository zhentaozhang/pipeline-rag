"""进程启动装配：日志、网络环境归一化、生命周期、应用工厂。

`app.main` 只是把这些拼起来给 uvicorn 用的薄入口；真正的启动逻辑在这里，
可以单独被测试与阅读。
"""

from app.bootstrap.app_factory import create_app
from app.bootstrap.lifespan import lifespan
from app.bootstrap.logging import configure_logging

__all__ = ["configure_logging", "create_app", "lifespan"]
