"""B1-4 CHUNK_* 接线契约：配置声明的分段参数必须真正决定 ChunkConfig。

问题背景：app/config/pipeline.py 的 ChunkSettings 声明了 recursive_max_chars /
recursive_overlap_chars / semantic_max_chars / semantic_min_chars / llm_enabled /
llm_max_chars，但唯一组装点 app/manage/service/document_strategy_service.py 里
父块硬编码 chunk_size=1500、不切分分支硬编码 999999，改 .env 完全没有效果。
"""

from __future__ import annotations

import inspect

from app.config import get_settings
from app.document.chunker.config import (
    NO_SPLIT_SIZE,
    ChunkConfig,
    chunk_config_from_settings,
    llm_chunking_enabled,
)


def test_recursive_config_uses_declared_char_limits() -> None:
    cfg = get_settings().chunk
    built = chunk_config_from_settings("recursive")
    assert isinstance(built, ChunkConfig)
    assert built.chunk_size == cfg.recursive_max_chars
    assert built.chunk_overlap == cfg.recursive_overlap_chars


def test_semantic_config_uses_declared_char_limits() -> None:
    cfg = get_settings().chunk
    built = chunk_config_from_settings("semantic")
    assert built.max_chunk_size == cfg.semantic_max_chars
    assert built.min_chunk_size == cfg.semantic_min_chars


def test_llm_config_uses_declared_char_limit() -> None:
    cfg = get_settings().chunk
    built = chunk_config_from_settings("llm")
    assert built.max_chunk_size == cfg.llm_max_chars


def test_structure_config_uses_merge_settings() -> None:
    cfg = get_settings().chunk
    built = chunk_config_from_settings("structure")
    assert built.merge_small_sections == cfg.merge_small_sections_enabled
    assert built.merge_target_tokens == cfg.merge_target_tokens
    assert built.merge_max_tokens == cfg.merge_max_tokens


def test_no_split_sentinel_is_effectively_unbounded() -> None:
    built = chunk_config_from_settings("no_split")
    assert built.chunk_size == NO_SPLIT_SIZE
    assert built.chunk_size >= 100_000  # 远大于任何真实父块，保证"不切分"


def test_unknown_mode_is_rejected() -> None:
    import pytest

    with pytest.raises(ValueError):
        chunk_config_from_settings("nope")


def test_llm_chunking_follows_chunk_llm_enabled(monkeypatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings.chunk, "llm_enabled", False)
    assert llm_chunking_enabled() is False
    monkeypatch.setattr(settings.chunk, "llm_enabled", True)
    assert llm_chunking_enabled() is True


def test_strategy_service_no_longer_hardcodes_chunk_sizes() -> None:
    from app.document.services import document_strategy_service as svc

    src = inspect.getsource(svc)
    assert "chunk_config_from_settings" in src
    assert "chunk_size=1500" not in src
    assert "chunk_size=999999" not in src


def test_llm_recommendation_respects_switch(monkeypatch) -> None:
    """CHUNK_RECOMMEND_LLM_WHEN_LOW_QUALITY=false 时不许推荐 LLM 切块。

    原状：判断写死为 `content_quality_level == 1 and char_count >= 500`，
    该开关零读取——最贵的 LLM 切块无法被关掉。
    """
    from app.config import get_settings
    from app.document.services.document_strategy_service import should_recommend_llm

    chunk_cfg = get_settings().chunk
    monkeypatch.setattr(chunk_cfg, "recommend_llm_when_low_quality", False, raising=False)
    assert should_recommend_llm(content_quality_level=1, char_count=5000) is False

    monkeypatch.setattr(chunk_cfg, "recommend_llm_when_low_quality", True, raising=False)
    assert should_recommend_llm(content_quality_level=1, char_count=5000) is True


def test_llm_recommendation_thresholds_unchanged() -> None:
    """开关打开时行为必须与接线前完全一致（质量等级 1 且 >=500 字）"""
    from app.document.services.document_strategy_service import should_recommend_llm

    assert should_recommend_llm(1, 500) is True
    assert should_recommend_llm(1, 499) is False
    assert should_recommend_llm(2, 5000) is False
    assert should_recommend_llm(3, 5000) is False
