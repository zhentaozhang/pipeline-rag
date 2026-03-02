"""应用包入口：在导入任何子模块之前保证 PROMETHEUS_MULTIPROC_DIR 存在。

只用标准库，不引入项目内依赖。原因见 docs/engineering-notes.md「app/__init__.py」。
"""

import contextlib
import os

# 小写形式是 prometheus_client 历史兼容名，两处都要认（与本项目
# app/observability/prometheus.py 的 _multiproc_dir() 保持一致）。
_multiproc_dir = os.environ.get("PROMETHEUS_MULTIPROC_DIR") or os.environ.get(
    "prometheus_multiproc_dir"  # noqa: SIM112
)
if _multiproc_dir:
    # 无权限等情况交给 prometheus_client 自己报错——那里的堆栈虽然晦涩，
    # 但至少是在真正的使用点，而不是被这里吞掉后无声降级。
    with contextlib.suppress(OSError):
        os.makedirs(_multiproc_dir, exist_ok=True)


def _read_version() -> str:
    """版本号唯一来源是已安装包的元数据（即 pyproject 的 version）。

    历史上 `app/main.py` 有两处硬编码 `"0.1.0"`（FastAPI(version=...) 与 `/` 路由），
    而 git tag 已经是 `v0.2.0`——发版时必然漂移。这里统一从元数据读，
    取不到（例如直接从源码目录运行、包未安装）再回退。
    """
    try:
        from importlib.metadata import version as _dist_version

        return _dist_version("pipeline-rag")
    except Exception:  # pragma: no cover — 只在包元数据缺失时走到
        return "0.0.0+unknown"


__version__ = _read_version()
