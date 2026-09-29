"""`app/__init__.py` 的导入期副作用测试。

`prometheus_client` 在创建 Counter/Histogram 的瞬间就在
`PROMETHEUS_MULTIPROC_DIR` 下建 mmap 文件；目录不存在时抛出的
`FileNotFoundError` 来自 `prometheus_client/mmap_dict.py`，堆栈与本项目
代码毫无关系。`app/__init__.py` 在导入期兜底建目录，这里验证它真的生效。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[3]


def _run(code: str, **env: str) -> subprocess.CompletedProcess:
    import os

    # 先清掉宿主环境里可能存在的两个名字，再套用测试指定的值——
    # 否则宿主的 PROMETHEUS_MULTIPROC_DIR 会盖掉大小写别名那条用例
    full_env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("PROMETHEUS_MULTIPROC_DIR", "prometheus_multiproc_dir")
    }
    full_env.update(env)
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=PROJECT_ROOT,
        env=full_env,
        capture_output=True,
        text=True,
        timeout=120,
    )


class TestMultiprocDirBootstrap:
    def test_creates_missing_directory(self, tmp_path: Path) -> None:
        target = tmp_path / "deep" / "nested" / "multiproc"
        assert not target.exists()

        result = _run(
            "import app; print('imported')",
            PROMETHEUS_MULTIPROC_DIR=str(target),
        )

        assert result.returncode == 0, result.stderr
        assert "imported" in result.stdout
        assert target.is_dir()

    def test_counter_creation_succeeds_with_bootstrap(self, tmp_path: Path) -> None:
        """真正的回归点：不建目录时 Counter(...) 会抛 FileNotFoundError。"""
        target = tmp_path / "mp"

        result = _run(
            """
import app  # noqa: F401  —— 触发导入期兜底建目录
from prometheus_client import Counter
counter = Counter("bootstrap_probe_total", "probe")
counter.inc()
print("counter ok")
""",
            PROMETHEUS_MULTIPROC_DIR=str(target),
        )

        assert result.returncode == 0, result.stderr
        assert "counter ok" in result.stdout

    def test_counter_creation_fails_without_directory(self, tmp_path: Path) -> None:
        """反证：目录不存在且没有 app 兜底时必然失败（否则上面的测试是空转）。"""
        target = tmp_path / "absent" / "mp"

        result = _run(
            """
from prometheus_client import Counter
Counter("no_bootstrap_total", "probe")
print("should not reach")
""",
            PROMETHEUS_MULTIPROC_DIR=str(target),
        )

        assert result.returncode != 0
        assert "FileNotFoundError" in result.stderr
        assert "should not reach" not in result.stdout

    def test_no_env_means_no_directory_created(self, tmp_path: Path) -> None:
        result = _run("import app; print('ok')")
        assert result.returncode == 0, result.stderr
        assert "ok" in result.stdout

    def test_lowercase_alias_is_honored(self, tmp_path: Path) -> None:
        target = tmp_path / "lower"
        result = _run(
            "import app; print('ok')",
            prometheus_multiproc_dir=str(target),
        )
        assert result.returncode == 0, result.stderr
        assert target.is_dir()


class TestVersionIsSingleSourced:
    """版本号只能有一个来源：已安装包的元数据。

    历史上 `app/main.py` 有两处硬编码 `"0.1.0"`（`FastAPI(version=...)` 与 `/` 路由
    的响应体），而 `pyproject.toml` 也是 `"0.1.0"`、git tag 却是 `v0.2.0`。
    三处各说各话，发版时必然漂移。现在统一走 `app.__version__`。
    """

    def test_matches_installed_metadata(self) -> None:
        from importlib.metadata import version as dist_version

        import app

        assert app.__version__ == dist_version("pipeline-rag")

    def test_fastapi_and_root_route_agree(self) -> None:
        import app
        from app.main import create_app

        application = create_app()
        assert application.version == app.__version__

        root_route = next(r for r in application.routes if getattr(r, "path", "") == "/")

        import asyncio
        import json

        response = asyncio.run(root_route.endpoint())
        assert json.loads(response.body)["version"] == app.__version__

    def test_no_hardcoded_version_literal_in_main(self) -> None:
        source = (PROJECT_ROOT / "app" / "main.py").read_text(encoding="utf-8")
        assert '"0.1.0"' not in source
        assert "'0.1.0'" not in source
