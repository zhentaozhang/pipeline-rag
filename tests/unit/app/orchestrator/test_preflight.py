"""请求级 JEV 预判：意图 + 导航意图合并为一次调用。

安全扫描不在这条路径上——这里只验证非安全头能被合并、以及在开关关闭/失败时
正确地返回 None（调用方据此回退单点调用）。
"""

from types import SimpleNamespace

import pytest

import app.orchestrator.preflight as preflight_module
from app.orchestrator.preflight import PreflightResult, decide_preflight
from app.orchestrator.query_rewriter import ChatQueryRewriteService


class _FakeJevClient:
    def __init__(self, answers=None, error=None):
        self.answers = answers if answers is not None else {}
        self.error = error
        self.calls: list[dict] = []

    async def system_one(self, state, questions):
        self.calls.append({"state": state, "questions": questions})
        if self.error:
            raise self.error
        return self.answers


def _cfg(*, intent=True, nav=True):
    return SimpleNamespace(
        jev=SimpleNamespace(
            intent_detection_enabled=intent,
            navigation_intent_enabled=nav,
        )
    )


def _install(monkeypatch, *, client, intent=True, nav=True):
    monkeypatch.setattr(preflight_module, "get_settings", lambda: _cfg(intent=intent, nav=nav))
    monkeypatch.setattr("app.infra.jev_client.get_jev_client", lambda: client)


def _answers(intent_choice="knowledge", intent_conf=0.9, nav_prob=0.8):
    return {
        "intent": {"choice": intent_choice, "confidence": intent_conf},
        "has_nav_intent": {"noul": nav_prob},
    }


class TestDecidePreflight:
    @pytest.mark.asyncio
    async def test_merges_intent_and_nav_in_one_call(self, monkeypatch):
        client = _FakeJevClient(_answers())
        _install(monkeypatch, client=client)

        result = await decide_preflight("文档里的配置", need_intent=True, need_nav=True)

        assert isinstance(result, PreflightResult)
        assert result.intent_jev == ("knowledge", 0.9, 1.0)
        assert result.nav_intent is True
        assert len(client.calls) == 1
        assert set(client.calls[0]["questions"]) == {"intent", "has_nav_intent"}

    @pytest.mark.asyncio
    async def test_intent_flag_off_asks_nav_only(self, monkeypatch):
        client = _FakeJevClient({"has_nav_intent": {"noul": 0.1}})
        _install(monkeypatch, client=client, intent=False, nav=True)

        result = await decide_preflight("文档里的配置", need_intent=True, need_nav=True)

        assert result is not None
        assert result.intent_jev is None
        assert result.nav_intent is False
        assert set(client.calls[0]["questions"]) == {"has_nav_intent"}

    @pytest.mark.asyncio
    async def test_both_flags_off_skips_call(self, monkeypatch):
        client = _FakeJevClient(_answers())
        _install(monkeypatch, client=client, intent=False, nav=False)

        assert await decide_preflight("q") is None
        assert client.calls == []

    @pytest.mark.asyncio
    async def test_failure_returns_none(self, monkeypatch):
        client = _FakeJevClient(error=RuntimeError("jev down"))
        _install(monkeypatch, client=client)

        assert await decide_preflight("q") is None

    @pytest.mark.asyncio
    async def test_missing_nav_head_stays_unknown(self, monkeypatch):
        client = _FakeJevClient({"intent": {"choice": "open", "confidence": 0.9}})
        _install(monkeypatch, client=client)

        result = await decide_preflight("q")

        assert result is not None
        assert result.intent_jev == ("open", 0.9, 1.0)
        assert result.nav_intent is None  # 未知，调用方应回退单点调用

    @pytest.mark.asyncio
    async def test_mode_requirement_skips_heads(self, monkeypatch):
        client = _FakeJevClient({"has_nav_intent": {"noul": 0.9}})
        _install(monkeypatch, client=client)

        await decide_preflight("q", need_intent=False, need_nav=True)

        assert set(client.calls[0]["questions"]) == {"has_nav_intent"}


class TestPrecomputedIntent:
    @pytest.mark.asyncio
    async def test_confident_precomputed_used_without_jev(self, monkeypatch):
        def _explode(*args, **kwargs):
            raise AssertionError("precomputed intent 不应再次调用 JEV")

        monkeypatch.setattr("app.orchestrator.query_rewriter.jev_decide_safe", _explode)
        service = ChatQueryRewriteService()

        intent, source = await service._resolve_intent("q", precomputed=("open", 0.9, 0.3))

        assert (intent, source) == ("open", "jev")

    @pytest.mark.asyncio
    async def test_gray_zone_precomputed_falls_back_to_rule(self, monkeypatch):
        def _explode(*args, **kwargs):
            raise AssertionError("灰区也不应再次调用 JEV")

        monkeypatch.setattr("app.orchestrator.query_rewriter.jev_decide_safe", _explode)
        service = ChatQueryRewriteService()

        intent, source = await service._resolve_intent("q", precomputed=("knowledge", 0.40, 0.05))

        assert source == "rule"
        assert intent in ("knowledge", "open", "ambiguous")


class TestResolveIntentToggle:
    @pytest.mark.asyncio
    async def test_document_mode_skips_intent_jev(self, monkeypatch):
        def _explode(*args, **kwargs):
            raise AssertionError("resolve_intent=False 时不应调用 JEV")

        monkeypatch.setattr("app.orchestrator.query_rewriter.jev_decide_safe", _explode)
        service = ChatQueryRewriteService()

        result = await service.rewrite("这是一个足够长的问题不需要改写处理", resolve_intent=False)

        assert result.needs_rewrite is False
        assert result.intent == "knowledge"
        assert result.intent_source == "skipped"
