"""父块向量：写入 chunk_role、以自身为 parent_block_id，并与子块同表共存。"""

from unittest.mock import AsyncMock, patch

import pytest

from app.common.utils import stable_id_to_int
from app.document.chunker import Chunk
from app.document.vectorizer import VectorizerService
from app.rag.channels.vector import VectorRetrievalChannel


def _parent():
    return Chunk(
        chunk_id="parent-1",
        doc_id="DOC-1",
        document_id=1,
        chunk_index=0,
        content="第一章 总则\n\n本制度适用于全体员工。",
        chunk_type="parent",
        section_title="总则",
        section_path="第一章",
        token_count=12,
    )


def _child(parent_id="parent-1"):
    return Chunk(
        chunk_id="child-1",
        doc_id="DOC-1",
        document_id=1,
        chunk_index=0,
        content="本制度适用于全体员工。",
        chunk_type="child",
        parent_chunk_id=parent_id,
        token_count=6,
    )


@pytest.mark.asyncio
async def test_vectorize_embeds_parent_and_child():
    provider = AsyncMock()
    provider.embed_batch.side_effect = lambda texts: [[0.1] * 4 for _ in texts]
    vectorizer = VectorizerService(provider=provider)

    with patch("app.infra.pg.transaction") as mock_tx:
        conn = AsyncMock()
        mock_tx.return_value.__aenter__.return_value = conn

        count = await vectorizer.vectorize([_parent(), _child()], task_id="1", document_name="制度")

    assert count == 1  # 返回值仍按 child 数计
    assert provider.embed_batch.await_count == 2  # 一次 child、一次 parent

    embed_sql, rows = conn.executemany.call_args_list[1][0]
    assert "chunk_role" in embed_sql
    assert "ON CONFLICT (document_id, chunk_role, chunk_no)" in embed_sql
    assert len(rows) == 2

    by_role = {row[20]: row for row in rows}
    assert set(by_role) == {"child", "parent"}

    child_row = by_role["child"]
    parent_row = by_role["parent"]
    # child 指向父块；parent 以自身为父节点
    assert child_row[5] == stable_id_to_int("parent-1")
    assert parent_row[5] == stable_id_to_int("parent-1")


@pytest.mark.asyncio
async def test_vectorize_without_parents_keeps_single_role():
    provider = AsyncMock()
    provider.embed_batch.return_value = [[0.1] * 4]
    vectorizer = VectorizerService(provider=provider)

    with patch("app.infra.pg.transaction") as mock_tx:
        conn = AsyncMock()
        mock_tx.return_value.__aenter__.return_value = conn
        await vectorizer.vectorize([_child()], task_id="1", document_name="制度")

    _, rows = conn.executemany.call_args_list[1][0]
    assert len(rows) == 1
    assert rows[0][20] == "child"


def test_exact_id_query_stays_child_only():
    from app.contracts import SubQuestion

    sub_q = SubQuestion(index=0, text="第8条怎么规定", tenant_id="t1")
    sql, _ = VectorRetrievalChannel._build_sql(sub_q, "[1]", 10)
    assert "chunk_role = 'child'" in sql


def test_conceptual_query_can_see_both_roles():
    from app.contracts import SubQuestion

    sub_q = SubQuestion(index=0, text="如何理解公司的请假制度与流程", tenant_id="t1")
    sql, _ = VectorRetrievalChannel._build_sql(sub_q, "[1]", 10, role=None)
    assert "chunk_role = 'child'" not in sql
    assert "chunk_role," in sql
