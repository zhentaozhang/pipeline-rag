"""B1-4 ES 索引名接线契约：es.*_index_name 必须真正决定客户端用的索引名。

原状：app/config/infra.py 声明了 keyword_index_name / navigation_index_name /
route_index_name，但 app/infra/es.py 用 f"{index_prefix}_document_chunk"，
app/infra/es.py 与 app/document/navigation_indexer.py 把
"pipeline_rag_navigation_index" 写死，app/infra/route_indexer.py 又自己拼前缀
⇒ 改 ES_KEYWORD_INDEX_NAME / ES_NAVIGATION_INDEX_NAME / ES_ROUTE_INDEX_NAME 全部无效。

约束：默认值必须与接线前的真实索引名完全一致（否则上线即查不到数据），
因此空值按 es.index_prefix 派生。
"""

from __future__ import annotations

from app.config.infra import ElasticsearchSettings


def test_index_names_default_to_prefix_derived_values() -> None:
    cfg = ElasticsearchSettings(_env_file=None, index_prefix="pipeline_rag")
    assert cfg.keyword_index_name == "pipeline_rag_document_chunk"
    assert cfg.navigation_index_name == "pipeline_rag_navigation_index"
    assert cfg.route_index_name == "pipeline_rag_knowledge_route"


def test_index_names_follow_index_prefix() -> None:
    cfg = ElasticsearchSettings(_env_file=None, index_prefix="tenant_a")
    assert cfg.keyword_index_name == "tenant_a_document_chunk"
    assert cfg.navigation_index_name == "tenant_a_navigation_index"
    assert cfg.route_index_name == "tenant_a_knowledge_route"


def test_explicit_index_names_win_over_prefix() -> None:
    cfg = ElasticsearchSettings(
        _env_file=None,
        index_prefix="tenant_a",
        keyword_index_name="custom_chunk",
        navigation_index_name="custom_nav",
        route_index_name="custom_route",
    )
    assert cfg.keyword_index_name == "custom_chunk"
    assert cfg.navigation_index_name == "custom_nav"
    assert cfg.route_index_name == "custom_route"


def test_runtime_constants_come_from_settings() -> None:
    from app.config import get_settings
    from app.document import navigation_indexer
    from app.infra import es, route_indexer

    cfg = get_settings().es
    assert cfg.keyword_index_name == es.CHUNK_INDEX
    assert cfg.navigation_index_name == es.NAVIGATION_INDEX
    assert cfg.navigation_index_name == navigation_indexer.NAVIGATION_INDEX
    assert cfg.route_index_name == route_indexer.ROUTE_INDEX


def test_no_hardcoded_index_name_literals_left() -> None:
    import inspect

    from app.document import navigation_indexer
    from app.infra import es

    for module in (es, navigation_indexer):
        src = inspect.getsource(module)
        assert '"pipeline_rag_navigation_index"' not in src, module.__name__
