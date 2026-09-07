"""JEV flag 白名单契约（B1-2）。

背景：`jev_decide` 用 `getattr(jev_cfg, flag, True)` 解析开关——flag 名写错时会
**默认按开启**处理并真的去打 JEV 服务：既浪费延迟，也让"开关关闭"在配置里看不出问题。
这里锁死两条契约：
1. 未在 JEVSettings 中声明的 flag 名 ⇒ 视为关闭，且不得发起任何调用；
2. 已声明但值为 False 的 flag ⇒ 视为关闭，同样不得发起调用。
"""

from __future__ import annotations

import pytest

from app.infra import jev_client
from app.infra.jev_client import jev_decide


class _ExplodingClient:
    """任何调用都算违约：白名单外的 flag 不该打服务。"""

    def __init__(self) -> None:
        self.calls = 0

    async def system_one(self, state: str, questions: dict[str, object]) -> dict[str, object]:
        self.calls += 1
        raise AssertionError("JEV 服务不应被调用")


@pytest.fixture
def exploding(monkeypatch: pytest.MonkeyPatch) -> _ExplodingClient:
    client = _ExplodingClient()
    monkeypatch.setattr(jev_client, "get_jev_client", lambda: client)
    return client


def _parse(answers: dict[str, object]) -> object:
    return answers


@pytest.mark.asyncio
async def test_unknown_flag_is_disabled_and_never_calls_service(exploding: _ExplodingClient):
    result = await jev_decide("typo_flag_not_in_settings", "state", {"q": {}}, _parse)

    assert result is None
    assert exploding.calls == 0


@pytest.mark.asyncio
async def test_disabled_flag_never_calls_service(exploding: _ExplodingClient):
    # citation_verify_enabled 默认为 False（见 app/config/jev.py）
    result = await jev_decide("citation_verify_enabled", "state", {"q": {}}, _parse)

    assert result is None
    assert exploding.calls == 0


@pytest.mark.asyncio
async def test_enabled_flag_does_call_service(monkeypatch: pytest.MonkeyPatch):
    class _Ok:
        calls = 0

        async def system_one(self, state, questions):
            _Ok.calls += 1
            return {"q": 1}

    monkeypatch.setattr(jev_client, "get_jev_client", lambda: _Ok())

    from app.config import get_settings

    # 全局 conftest 默认关闭 JEV 各环节开关（单测确定性与 CI 对齐），这里显式开启
    monkeypatch.setattr(get_settings().jev, "guardrail_enabled", True, raising=False)

    result = await jev_decide("guardrail_enabled", "state", {"q": {}}, _parse)

    assert result == {"q": 1}
    assert _Ok.calls == 1
