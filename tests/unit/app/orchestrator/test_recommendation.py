import json
import types

import pytest

import app.orchestrator.recommendation as recommendation_module
from app.contracts.history import MemoryContext
from app.orchestrator.recommendation import RecommendationService
from tests.fakes import FakeLLMClient


def make_settings(enabled=True):
    return types.SimpleNamespace(
        llm=types.SimpleNamespace(model="m"),
        recommendation=types.SimpleNamespace(enabled=enabled, timeout_ms=5000),
    )


class TestGenerateRecommendations:
    @pytest.mark.asyncio
    async def test_disabled_returns_empty(self, monkeypatch):
        monkeypatch.setattr(recommendation_module, "settings", make_settings(enabled=False))
        svc = RecommendationService()
        assert await svc.generate_recommendations("q", "a", MemoryContext()) == []

    @pytest.mark.asyncio
    async def test_success(self, monkeypatch):
        client = FakeLLMClient(
            content=json.dumps({"recommendations": ["追问1", "追问2", "追问3", "追问4"]})
        )
        monkeypatch.setattr(recommendation_module, "get_chat_client", lambda: client)
        monkeypatch.setattr(recommendation_module, "settings", make_settings())
        out = await RecommendationService().generate_recommendations("q", "a", MemoryContext())
        assert out == ["追问1", "追问2", "追问3"]
        assert client.calls[0]["max_tokens"] == 200

    @pytest.mark.asyncio
    async def test_empty_content_returns_empty(self, monkeypatch):
        client = FakeLLMClient(content=None)
        monkeypatch.setattr(recommendation_module, "get_chat_client", lambda: client)
        monkeypatch.setattr(recommendation_module, "settings", make_settings())
        assert (
            await RecommendationService().generate_recommendations("q", "a", MemoryContext()) == []
        )

    @pytest.mark.asyncio
    async def test_invalid_json_returns_empty(self, monkeypatch):
        client = FakeLLMClient(content="oops")
        monkeypatch.setattr(recommendation_module, "get_chat_client", lambda: client)
        monkeypatch.setattr(recommendation_module, "settings", make_settings())
        assert (
            await RecommendationService().generate_recommendations("q", "a", MemoryContext()) == []
        )

    @pytest.mark.asyncio
    async def test_llm_error_returns_empty(self, monkeypatch):
        client = FakeLLMClient(error=RuntimeError("down"))
        monkeypatch.setattr(recommendation_module, "get_chat_client", lambda: client)
        monkeypatch.setattr(recommendation_module, "settings", make_settings())
        assert (
            await RecommendationService().generate_recommendations("q", "a", MemoryContext()) == []
        )
