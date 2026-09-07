"""模型回退管理器（免费额度耗尽 → 切下一个模型的兜底链路）。

补测动机（第四轮 P1）：`app/infra/model_fallback.py` 123 行 19% 覆盖，
但它是 `app/executors/rag.py:253`、`app/chat/service_executor.py:475`、
`app/chat/tasks.py:252` 三处真实调用路径的唯一兜底。写测试时发现两个真实缺陷，
见 TestExplicitModelIsIgnored 与 TestExtraBodyMutation。
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.infra.model_fallback import FALLBACK_CHAIN, ModelFallbackManager


class _Completions:
    def __init__(self, outcomes: list[Any]):
        self._outcomes = list(outcomes)
        self.calls: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class _Client:
    def __init__(self, outcomes: list[Any]):
        self.chat = type("_Chat", (), {"completions": _Completions(outcomes)})()


def _ok(name: str = "resp") -> dict[str, str]:
    return {"id": name}


class TestChain:
    def test_explicit_chain_is_used(self):
        mgr = ModelFallbackManager(client=_Client([]), chain=["a", "b"])
        assert mgr._chain == ["a", "b"]

    def test_default_chain_puts_current_model_first(self, monkeypatch):
        from app.config import get_settings

        monkeypatch.setattr(get_settings().llm, "model", "deepseek-v4-pro", raising=False)
        mgr = ModelFallbackManager(client=_Client([]), chain=None)
        assert mgr._chain[0] == "deepseek-v4-pro"
        assert len(mgr._chain) == len({*FALLBACK_CHAIN, "deepseek-v4-pro"})

    def test_switch_returns_none_at_end(self):
        mgr = ModelFallbackManager(client=_Client([]), chain=["a"])
        assert mgr._switch_to_next() is None
        assert mgr._switched is False

    def test_switch_advances_and_flags(self):
        mgr = ModelFallbackManager(client=_Client([]), chain=["a", "b"])
        assert mgr._switch_to_next() == "b"
        assert mgr._switched is True
        assert mgr._chain[mgr._current_index] == "b"


class TestHappyPath:
    async def test_returns_first_response(self):
        client = _Client([_ok()])
        mgr = ModelFallbackManager(client=client, chain=["a"])
        assert await mgr.chat_completion(messages=[]) == {"id": "resp"}
        assert client.chat.completions.calls[0]["model"] == "a"

    async def test_disables_thinking_by_default(self):
        """DeepSeek 思考模式会吃掉 max_tokens 导致 content 为空，必须默认关掉"""
        client = _Client([_ok()])
        mgr = ModelFallbackManager(client=client, chain=["a"])
        await mgr.chat_completion(messages=[])
        assert client.chat.completions.calls[0]["extra_body"] == {"thinking": {"type": "disabled"}}

    async def test_keeps_caller_extra_body(self):
        client = _Client([_ok()])
        mgr = ModelFallbackManager(client=client, chain=["a"])
        await mgr.chat_completion(messages=[], extra_body={"top_k": 5})
        assert client.chat.completions.calls[0]["extra_body"] == {
            "top_k": 5,
            "thinking": {"type": "disabled"},
        }


class TestQuotaFallback:
    async def test_quota_error_switches_model(self):
        client = _Client([RuntimeError("AllocationQuota.FreeTierOnly"), _ok()])
        mgr = ModelFallbackManager(client=client, chain=["a", "b"])
        assert await mgr.chat_completion(messages=[]) == {"id": "resp"}
        assert [c["model"] for c in client.chat.completions.calls] == ["a", "b"]
        assert mgr._switched is True

    async def test_free_tier_lowercase_also_matches(self):
        client = _Client([RuntimeError("quota exceeded for free tier"), _ok()])
        mgr = ModelFallbackManager(client=client, chain=["a", "b"])
        await mgr.chat_completion(messages=[])
        assert len(client.chat.completions.calls) == 2

    async def test_all_exhausted_raises(self):
        client = _Client([RuntimeError("AllocationQuota.FreeTierOnly")] * 2)
        mgr = ModelFallbackManager(client=client, chain=["a", "b"])
        with pytest.raises(RuntimeError, match="所有模型已耗尽"):
            await mgr.chat_completion(messages=[])

    async def test_quota_does_not_retry_same_model(self):
        """额度耗尽重试同一模型没有意义，必须立刻换"""
        client = _Client([RuntimeError("AllocationQuota.FreeTierOnly")] * 3)
        mgr = ModelFallbackManager(client=client, chain=["a", "b"])
        with pytest.raises(RuntimeError):
            await mgr.chat_completion(messages=[], max_retries_per_model=3)
        assert [c["model"] for c in client.chat.completions.calls] == ["a", "b"]


class TestRateLimitRetry:
    async def test_429_retries_same_model(self, monkeypatch):
        sleeps: list[float] = []

        async def fake_sleep(sec: float) -> None:
            sleeps.append(sec)

        monkeypatch.setattr(asyncio, "sleep", fake_sleep)
        client = _Client([RuntimeError("HTTP 429 Too Many Requests"), _ok()])
        mgr = ModelFallbackManager(client=client, chain=["a"])
        assert await mgr.chat_completion(messages=[]) == {"id": "resp"}
        assert sleeps == [4.0]  # 2 ** (0+1) * 2

    async def test_429_gives_up_after_max_retries(self, monkeypatch):
        async def fake_sleep(sec: float) -> None:
            return None

        monkeypatch.setattr(asyncio, "sleep", fake_sleep)
        client = _Client([RuntimeError("429")] * 2)
        mgr = ModelFallbackManager(client=client, chain=["a"])
        with pytest.raises(RuntimeError, match="429"):
            await mgr.chat_completion(messages=[], max_retries_per_model=2)
        assert len(client.chat.completions.calls) == 2


class TestOtherErrors:
    async def test_non_quota_non_429_raises_immediately(self):
        client = _Client([ValueError("bad request"), _ok()])
        mgr = ModelFallbackManager(client=client, chain=["a", "b"])
        with pytest.raises(ValueError, match="bad request"):
            await mgr.chat_completion(messages=[])
        assert len(client.chat.completions.calls) == 1
        assert mgr._switched is False


class TestExplicitModel:
    async def test_explicit_model_is_honoured(self):
        """修复前：显式传 model 会被静默丢弃，循环里始终取 chain 当前项。"""
        client = _Client([_ok()])
        mgr = ModelFallbackManager(client=client, chain=["chain-model"])
        await mgr.chat_completion(messages=[], model="explicit-model")
        assert client.chat.completions.calls[0]["model"] == "explicit-model"

    async def test_explicit_model_still_falls_back_along_chain(self):
        client = _Client([RuntimeError("AllocationQuota.FreeTierOnly"), _ok()])
        mgr = ModelFallbackManager(client=client, chain=["a", "b"])
        await mgr.chat_completion(messages=[], model="a")
        assert [c["model"] for c in client.chat.completions.calls] == ["a", "b"]

    async def test_explicit_model_not_in_chain_exhausts(self):
        client = _Client([RuntimeError("AllocationQuota.FreeTierOnly"), _ok()])
        mgr = ModelFallbackManager(client=client, chain=["a", "b"])
        # 显式 model 不在链里 → [explicit, a, b]，第二档是 a 而不是 b
        await mgr.chat_completion(messages=[], model="explicit")
        assert [c["model"] for c in client.chat.completions.calls] == ["explicit", "a"]


class TestExtraBodyIsolation:
    async def test_caller_dict_is_not_mutated(self):
        """修复前：``body = kwargs.pop("extra_body", {})`` 直接改了调用方的 dict。"""
        client = _Client([_ok()])
        mgr = ModelFallbackManager(client=client, chain=["a"])
        payload: dict[str, Any] = {"top_k": 1}
        await mgr.chat_completion(messages=[], extra_body=payload)
        assert payload == {"top_k": 1}

    async def test_extra_body_survives_retry(self):
        """修复前：pop 在 retry 循环内，第一次 429 重试后 extra_body 就丢了。"""
        client = _Client([RuntimeError("429"), _ok()])
        mgr = ModelFallbackManager(client=client, chain=["a"])
        with pytest.MonkeyPatch.context() as mp:

            async def no_sleep(sec: float) -> None:
                return None

            mp.setattr(asyncio, "sleep", no_sleep)
            await mgr.chat_completion(messages=[], extra_body={"top_k": 7})
        assert [c["extra_body"].get("top_k") for c in client.chat.completions.calls] == [7, 7]
