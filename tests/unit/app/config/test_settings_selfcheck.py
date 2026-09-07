"""B1-5 启动自检契约。

原状：配置错误要等到第一次上传/第一次对话才暴露，而且暴露成业务异常
（例如 CHUNK_RECURSIVE_OVERLAP_CHARS >= CHUNK_RECURSIVE_MAX_CHARS 会让递归切分
无法前进，ES 索引名含大写会让建索引直接 400）。这里把这类组合判在启动时。
"""

from __future__ import annotations

import inspect
from types import SimpleNamespace

import pytest

from app.config.selfcheck import SettingsSelfCheckError, check_settings


def _settings(**over):
    """最小可控配置：只有自检读到的字段。"""
    base = dict(
        chunk=SimpleNamespace(
            recursive_max_chars=800,
            recursive_overlap_chars=120,
            semantic_min_chars=240,
            semantic_max_chars=700,
        ),
        es=SimpleNamespace(
            keyword_index_name="pipeline_rag_document_chunk",
            navigation_index_name="pipeline_rag_navigation_index",
            route_index_name="pipeline_rag_knowledge_route",
        ),
        redis=SimpleNamespace(lease_ttl_seconds=30, renew_interval_seconds=10),
        memory=SimpleNamespace(stuck_turn_timeout_minutes=30),
        rate_limit=SimpleNamespace(
            chat_calls=60,
            chat_window_seconds=60,
            auth_calls=20,
            auth_window_seconds=60,
            manage_calls=120,
            manage_window_seconds=60,
        ),
    )
    for key, value in over.items():
        base[key] = value
    return SimpleNamespace(**base)


def test_healthy_settings_produce_no_findings() -> None:
    result = check_settings(_settings())
    assert result.fatal == ()
    assert result.warnings == ()
    result.raise_if_fatal()  # 不应抛出


def test_chunk_overlap_not_smaller_than_size_is_fatal() -> None:
    result = check_settings(
        _settings(
            chunk=SimpleNamespace(
                recursive_max_chars=512,
                recursive_overlap_chars=512,
                semantic_min_chars=240,
                semantic_max_chars=700,
            )
        )
    )
    assert any("CHUNK_RECURSIVE_OVERLAP_CHARS" in item for item in result.fatal)
    with pytest.raises(SettingsSelfCheckError):
        result.raise_if_fatal()


def test_semantic_bounds_inverted_is_fatal() -> None:
    result = check_settings(
        _settings(
            chunk=SimpleNamespace(
                recursive_max_chars=800,
                recursive_overlap_chars=120,
                semantic_min_chars=900,
                semantic_max_chars=700,
            )
        )
    )
    assert any("CHUNK_SEMANTIC_MIN_CHARS" in item for item in result.fatal)


@pytest.mark.parametrize("bad_name", ["Pipeline_RAG_Chunk", "pipeline rag chunk", "_hidden", ""])
def test_invalid_es_index_names_are_fatal(bad_name: str) -> None:
    result = check_settings(
        _settings(
            es=SimpleNamespace(
                keyword_index_name=bad_name,
                navigation_index_name="pipeline_rag_navigation_index",
                route_index_name="pipeline_rag_knowledge_route",
            )
        )
    )
    assert any("ES_KEYWORD_INDEX_NAME" in item for item in result.fatal)


def test_lease_renew_interval_must_be_smaller_than_ttl() -> None:
    result = check_settings(
        _settings(redis=SimpleNamespace(lease_ttl_seconds=30, renew_interval_seconds=30))
    )
    assert any("REDIS_RENEW_INTERVAL_SECONDS" in item for item in result.fatal)


def test_reaper_threshold_below_sse_ttl_only_warns() -> None:
    result = check_settings(_settings(memory=SimpleNamespace(stuck_turn_timeout_minutes=2)))
    assert result.fatal == ()
    assert any("MEMORY_STUCK_TURN_TIMEOUT_MINUTES" in item for item in result.warnings)


def test_lifespan_runs_self_check_before_infra_init() -> None:
    from app import main

    src = inspect.getsource(main.lifespan)
    assert "check_settings(" in src
    # 自检必须在数据库/ES 初始化之前
    assert src.index("check_settings(") < src.index("init_db(")
