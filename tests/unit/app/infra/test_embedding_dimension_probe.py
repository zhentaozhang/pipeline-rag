"""Embedding 维度一致性体检（S9）：启动期只读探测，不阻断写入。

真实故障形态：`.env.example` 写 `LLM_EMBEDDING_DIMENSIONS=1024`（bge-m3），
代码默认 1536 —— 两套向量空间。配置漂移后，pgvector 列维度与配置不一致，
`_ensure_pg_tables()` 里那句 `ALTER COLUMN embedding TYPE VECTOR(n)` 被
`contextlib.suppress(Exception)` 吞掉，直到第一次检索/入库才以
"expected 1024 dimensions, not 1536" 的形式炸在业务链路上。
"""

from __future__ import annotations

from typing import Any


class _FakeConn:
    def __init__(self, row: Any = None, error: BaseException | None = None) -> None:
        self._row = row
        self._error = error
        self.queries: list[str] = []

    async def fetchrow(self, sql: str, *args: object) -> Any:
        self.queries.append(sql)
        if self._error is not None:
            raise self._error
        return self._row


class _FakePool:
    def __init__(self, conn: _FakeConn) -> None:
        self._conn = conn

    def acquire(self):  # 返回 async context manager
        conn = self._conn

        class _Ctx:
            async def __aenter__(self) -> _FakeConn:
                return conn

            async def __aexit__(self, *_exc: object) -> bool:
                return False

        return _Ctx()


async def test_probe_reports_mismatch_without_raising() -> None:
    from app.infra.pg import probe_embedding_dimension

    pool = _FakePool(_FakeConn(row={"atttypmod": 1024}))

    report = await probe_embedding_dimension(expected=1536, pool=pool)  # type: ignore[arg-type]

    assert report.status == "mismatch"
    assert (report.expected, report.actual) == (1536, 1024)


async def test_probe_reports_ok_when_dimensions_agree() -> None:
    from app.infra.pg import probe_embedding_dimension

    pool = _FakePool(_FakeConn(row={"atttypmod": 1536}))

    report = await probe_embedding_dimension(expected=1536, pool=pool)  # type: ignore[arg-type]

    assert report.status == "ok"
    assert report.actual == 1536


async def test_probe_flags_untyped_vector_column() -> None:
    """typmod=-1 表示 `VECTOR` 无固定维度：HNSW 建不起来，检索必然全表扫。"""
    from app.infra.pg import probe_embedding_dimension

    pool = _FakePool(_FakeConn(row={"atttypmod": -1}))

    report = await probe_embedding_dimension(expected=1536, pool=pool)  # type: ignore[arg-type]

    assert report.status == "untyped"
    assert report.actual is None


async def test_probe_degrades_to_unknown_when_table_missing() -> None:
    from app.infra.pg import probe_embedding_dimension

    pool = _FakePool(
        _FakeConn(error=RuntimeError('relation "pipeline_rag_document_embedding" does not exist'))
    )

    report = await probe_embedding_dimension(expected=1536, pool=pool)  # type: ignore[arg-type]

    assert report.status == "unknown"
    assert report.actual is None
    assert "relation" in (report.detail or "")


async def test_probe_skips_when_expected_dimension_not_positive() -> None:
    from app.infra.pg import probe_embedding_dimension

    pool = _FakePool(_FakeConn(row={"atttypmod": 1536}))

    report = await probe_embedding_dimension(expected=0, pool=pool)  # type: ignore[arg-type]

    assert report.status == "skipped"
    assert pool._conn.queries == []
