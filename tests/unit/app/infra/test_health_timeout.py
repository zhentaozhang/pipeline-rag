"""健康检查逐项超时（B1-7）测试。

重点验证：单个下游探测挂死时，聚合 healthcheck 不会整体超时，而是把该项标记为
down + timeout 错误。通过 monkeypatch 模块级 _probe_* 函数为可控协程来构造场景。
"""

from __future__ import annotations

import asyncio

import pytest

import app.infra.health as health


def _patch_probes(monkeypatch, behaviors: dict[str, object]) -> None:
    """把各 _probe_* 替换为按 name 返回指定行为的协程。"""
    names = [
        "mysql",
        "postgresql",
        "redis",
        "elasticsearch",
        "minio",
        "neo4j",
        "llm",
        "embedding",
    ]
    for name in names:

        async def _fake(_name=name):
            behavior = behaviors.get(_name, {"status": "up"})
            if callable(behavior):
                return await behavior()
            if isinstance(behavior, Exception):
                raise behavior
            return behavior

        monkeypatch.setattr(health, f"_probe_{name}", _fake)
    monkeypatch.setattr(health, "_health_cache", None)
    monkeypatch.setattr(health, "_health_cache_time", 0.0)


@pytest.mark.asyncio
async def test_all_probes_up_aggregates_ok(monkeypatch):
    _patch_probes(monkeypatch, {})
    payload = await health.check_all()
    assert payload["status"] == "ok"
    assert payload["checks"]["mysql"] == {"status": "up"}


@pytest.mark.asyncio
async def test_slow_probe_times_out_instead_of_hanging(monkeypatch):
    # mysql 探测挂死（永不返回），其余正常；timeout 设为 0.05s 加速测试。

    async def _hang():
        await asyncio.sleep(10)
        return {"status": "up"}

    _patch_probes(monkeypatch, {"mysql": _hang})

    # 通过 settings.health.probe_timeout_seconds 控制超时；monkeypatch app.config.get_settings
    import types

    fake_settings = types.SimpleNamespace(health=types.SimpleNamespace(probe_timeout_seconds=0.05))
    monkeypatch.setattr("app.config.get_settings", lambda: fake_settings)

    payload = await health.check_all()
    mysql_check = payload["checks"]["mysql"]
    assert mysql_check["status"] == "down"
    assert "timed out" in mysql_check["error"]
    # 其余项不受影响
    assert payload["checks"]["redis"] == {"status": "up"}


@pytest.mark.asyncio
async def test_probe_exception_marks_error(monkeypatch):
    _patch_probes(monkeypatch, {"redis": RuntimeError("boom")})
    payload = await health.check_all()
    assert payload["checks"]["redis"]["status"] == "error"
    assert payload["checks"]["redis"]["error"] == "boom"
    # 有 down/error 项 → 整体 degraded
    assert payload["status"] == "degraded"
