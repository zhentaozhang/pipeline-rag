"""DocumentStructureAmbiguityResolver 的 JEV 路径单测（mock JEV）。"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.document.structure.ambiguity import DocumentStructureAmbiguityResolver
from app.document.structure.models import (
    DocumentStructureSignal,
    DocumentStructureSignalKind,
)


def _signal(line_no: int) -> DocumentStructureSignal:
    return DocumentStructureSignal(
        line_no=line_no,
        raw_text=f"line {line_no}",
        normalized_text=f"line {line_no}",
        kind=DocumentStructureSignalKind.HEADING_CANDIDATE,
        confidence=0.6,
    )


def _patch_jev(answers: dict):
    mock = MagicMock()
    mock.system_one = AsyncMock(return_value=answers)
    return patch("app.infra.jev_client.get_jev_client", return_value=mock)


def _enable(monkeypatch):
    from app.config import get_settings

    monkeypatch.setattr(get_settings().jev, "structure_ambiguity_enabled", True)


@pytest.mark.asyncio
async def test_resolve_via_jev_applies_kind_and_level(monkeypatch):
    _enable(monkeypatch)
    resolver = DocumentStructureAmbiguityResolver()
    signals = [_signal(3), _signal(7)]
    answers = {
        "kind_3": {"choice": "heading", "confidence": 0.9},
        "level_3": {"score": "二级标题", "confidence": 0.8},
        "kind_7": {"choice": "body", "confidence": 0.9},
        "level_7": {"score": "一级标题", "confidence": 0.8},
    }
    with _patch_jev(answers):
        merged = await resolver._resolve_via_jev(
            ["a", "b", "c", "d", "e", "f", "g"], signals, signals
        )

    assert merged is not None
    assert merged[0].kind == DocumentStructureSignalKind.HEADING
    assert merged[0].level_hint == 2
    assert merged[1].kind == DocumentStructureSignalKind.BODY
    assert merged[1].level_hint is None


@pytest.mark.asyncio
async def test_resolve_via_jev_missing_kind_returns_none(monkeypatch):
    _enable(monkeypatch)
    resolver = DocumentStructureAmbiguityResolver()
    signals = [_signal(3)]
    with _patch_jev({"level_3": {"score": "一级标题"}}):
        assert await resolver._resolve_via_jev(["a", "b", "c"], signals, signals) is None


@pytest.mark.asyncio
async def test_resolve_via_jev_empty_returns_none(monkeypatch):
    _enable(monkeypatch)
    resolver = DocumentStructureAmbiguityResolver()
    signals = [_signal(3)]
    with _patch_jev({}):
        assert await resolver._resolve_via_jev(["a", "b", "c"], signals, signals) is None


class TestJevStateFormat:
    """state 里不得出现 Markdown 标题语法。

    待判定内容本身就是"这行是不是标题"，若把候选块包在 `### ` 里，等于在提示词中
    预置答案。2026-11-24 的对照实测（同容器、同选项）：`### 候选行 1` 得 0.417，
    去掉 Markdown 得 0.708，全量 60 条上是 0.450 vs 0.683。
    """

    def _resolver(self):
        return DocumentStructureAmbiguityResolver()

    def test_state_has_no_markdown_heading_prefix(self):
        resolver = self._resolver()
        state = resolver._build_jev_state([_signal(1)], ["关于我们"])
        assert not state.lstrip().startswith("#")
        assert "###" not in state

    def test_state_keeps_line_number_marker(self):
        resolver = self._resolver()
        state = resolver._build_jev_state([_signal(1)], ["关于我们"])
        assert "候选行 1" in state
        assert ">> 1: 关于我们" in state

    def test_every_line_of_state_is_free_of_heading_syntax(self):
        resolver = self._resolver()
        state = resolver._build_jev_state([_signal(1), _signal(3)], ["a", "b", "c"])
        for line in state.splitlines():
            assert not line.lstrip().startswith("#")
