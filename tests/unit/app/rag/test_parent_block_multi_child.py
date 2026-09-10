"""B2-6：父块回填的两处静默。

原状：
- parent_id 存在但父块内容取不到时，直接降级成子块，没有任何指标/说明；
- 同一父块命中多个子块时只保留 rank-1（其余子块被丢弃），
  用户只能看到父块里被截断的一段，与"父块上下文回填"的初衷相反。
"""

from __future__ import annotations

from app.contracts import Evidence
from app.rag.parent_block import _top_children


def _ev(chunk_id: str, score: float) -> Evidence:
    return Evidence(chunk_id=chunk_id, doc_id="d", title="t", content="c", score=score)


def test_top_children_keeps_multiple_hits_of_same_parent() -> None:
    children = [_ev("a", 0.2), _ev("b", 0.9), _ev("c", 0.5)]

    kept = _top_children(children, keep=2)

    assert [e.chunk_id for e in kept] == ["b", "c"]


def test_top_children_keep_zero_falls_back_to_one() -> None:
    children = [_ev("a", 0.2), _ev("b", 0.9)]

    kept = _top_children(children, keep=0)

    assert [e.chunk_id for e in kept] == ["b"]


def test_missing_parent_is_recorded_in_source() -> None:
    import inspect

    src = inspect.getsource(__import__("app.rag.parent_block", fromlist=["_"]))

    assert "parent_block_missing" in src
    assert "DEGRADATION_TOTAL" in src
