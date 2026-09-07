"""B2-7：引用校验的结论必须分别渲染给用户。

原状：service_executor 只对"有引用但没被支持"这一种情况吐统一文案，
而校验其实有 6 种 status（deterministic_unsupported / no_evidence / no_citation /
jev_judged / judged / error），其中"校验根本没跑起来（error）"与
"确定性地编造了引用（deterministic_unsupported）"对用户是完全不同的含义。
"""

from __future__ import annotations

from app.chat.citation_verifier import render_citation_notice


def test_deterministic_unsupported_tells_fabrication() -> None:
    text = render_citation_notice(
        {"status": "deterministic_unsupported", "unsupported": [1, 2]}, bad_refs=[1, 2]
    )

    assert text is not None
    assert "未能在检索证据中找到" in text


def test_verifier_error_tells_unverified_not_fabricated() -> None:
    text = render_citation_notice({"status": "error", "unknown_refs": [3]}, bad_refs=[3])

    assert text is not None
    assert "未完成校验" in text
    assert "未能在检索证据中找到" not in text


def test_judged_unsupported_lists_bad_refs() -> None:
    text = render_citation_notice({"status": "judged", "unsupported": [4]}, bad_refs=[4])

    assert text is not None
    assert "[4]" in text


def test_ok_status_renders_nothing() -> None:
    assert render_citation_notice({"status": "jev_judged"}, bad_refs=[]) is None
    assert render_citation_notice({"status": "no_citation"}, bad_refs=[]) is None
