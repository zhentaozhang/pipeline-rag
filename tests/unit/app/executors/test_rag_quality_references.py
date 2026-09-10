"""T19-4：审核 prompt 必须带上本轮引用的资料标题。

审查证据（实施前）：
- `app/executors/rag.py:104` 的 `AnswerQualityChecker.check()` 接收
  `reference_titles: list[str] | None = None`，但方法体从未用它；
- 两个调用点 `app/executors/rag.py:428`、`:496` 都老老实实传了
  `reference_titles=[r.get("title", "") for r in self.task.references]`；
- `app/templates/quality_check.j2` 只渲染 `question` 和 `answer`
  → 「基于证据」这一评分维度只能看着回答本身猜，无法核对 [1][2] 是否真落在引用资料上。
"""

from __future__ import annotations

import types

import pytest

import app.executors.quality as quality_module
from app.executors.rag import AnswerQualityChecker


def _settings(**rag):
    defaults = dict(
        quality_enabled=True,
        quality_min_score=8.0,
        quality_check_timeout_seconds=5.0,
        quality_max_retries=1,
    )
    defaults.update(rag)
    return types.SimpleNamespace(rag=types.SimpleNamespace(**defaults))


@pytest.fixture(autouse=True)
def _stub_jev(monkeypatch):
    async def _none(self, question, answer):
        return None

    monkeypatch.setattr(AnswerQualityChecker, "_jev_quality_score", _none)


class _Capturing(AnswerQualityChecker):
    def __init__(self) -> None:
        super().__init__()
        self.prompts: list[str] = []

    async def _call_llm(self, prompt):
        self.prompts.append(prompt)
        return {"score": 9, "issues": [], "suggestion": "", "dimensions": {}}


@pytest.mark.asyncio
async def test_reference_titles_reach_the_prompt(monkeypatch):
    monkeypatch.setattr(quality_module, "settings", _settings())
    checker = _Capturing()

    await checker.check(
        "差旅报销标准是多少？",
        "根据《差旅管理制度》[1]，一线城市住宿上限 600 元。[1]",
        reference_titles=["差旅管理制度", "员工手册"],
    )

    prompt = checker.prompts[0]
    assert "差旅管理制度" in prompt
    assert "员工手册" in prompt
    assert "本轮回答引用的资料标题" in prompt
    # 「基于证据」维度必须说明如何对照这些标题
    assert "基于证据" in prompt


@pytest.mark.asyncio
async def test_no_titles_means_no_section(monkeypatch):
    monkeypatch.setattr(quality_module, "settings", _settings())
    checker = _Capturing()

    await checker.check("q", "a" * 40)

    prompt = checker.prompts[0]
    assert "本轮回答引用的资料标题" not in prompt


@pytest.mark.asyncio
async def test_blank_titles_are_filtered_out(monkeypatch):
    monkeypatch.setattr(quality_module, "settings", _settings())
    checker = _Capturing()

    await checker.check("q", "a" * 40, reference_titles=["", "   ", "\n", "有效标题"])

    prompt = checker.prompts[0]
    assert "有效标题" in prompt
    # 空的 - 列表项不应该出现
    assert "- \n" not in prompt


def test_build_prompt_directly_filters_whitespace_titles():
    checker = AnswerQualityChecker()
    prompt = checker._build_prompt("q", "a", ["  标题 A  ", ""])
    assert "标题 A" in prompt
