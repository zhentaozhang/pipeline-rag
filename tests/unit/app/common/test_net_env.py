"""网络环境规范化契约。

实测背景：本机 `NO_PROXY=localhost,127.0.0.1,::1,[::1]` 会让 httpx 在构造
`AsyncOpenAI` / `AsyncClient` 时抛 `httpx.InvalidURL: Invalid port: ':1]'`
（httpx 把 no_proxy 每项编译成 URLPattern，`[::1]` 不是合法 pattern）。
表现是 `pytest tests/unit` 出现 50 failed + 1 collection error，且真实部署
会在"建立第一个 LLM 客户端"时崩，错误信息与业务毫无关系。

这里锁定的契约：把 httpx 无法解析的 no_proxy 条目剔除（无括号等价形式可保留），
并且在发生修正时返回被剔除的条目，便于启动日志留下证据。
"""

from __future__ import annotations

import os

from app.common.net import normalize_no_proxy_env, sanitize_no_proxy


def test_bracketed_ipv6_is_removed() -> None:
    cleaned, removed = sanitize_no_proxy("localhost,127.0.0.1,::1,[::1]")
    assert "[::1]" not in cleaned
    assert removed == ("[::1]",)
    # 其余条目原样保留（顺序不变）
    assert cleaned.split(",") == ["localhost", "127.0.0.1", "::1"]


def test_clean_value_is_untouched() -> None:
    cleaned, removed = sanitize_no_proxy("localhost,127.0.0.1,*.internal")
    assert cleaned == "localhost,127.0.0.1,*.internal"
    assert removed == ()


def test_whitespace_and_empty_entries_are_normalized() -> None:
    cleaned, removed = sanitize_no_proxy(" localhost , , 10.0.0.0/8 ")
    assert cleaned == "localhost,10.0.0.0/8"
    assert removed == ("",)


def test_wildcard_and_empty_value_are_preserved() -> None:
    assert sanitize_no_proxy("*")[0] == "*"
    assert sanitize_no_proxy("")[0] == ""


def test_normalize_env_rewrites_both_cases(monkeypatch) -> None:
    monkeypatch.setenv("NO_PROXY", "localhost,[::1]")
    monkeypatch.setenv("no_proxy", "localhost,[::1]")

    removed = normalize_no_proxy_env()

    assert removed == ("[::1]",)
    assert os.environ["NO_PROXY"] == "localhost"
    assert os.environ["no_proxy"] == "localhost"


def test_normalize_env_is_noop_when_clean(monkeypatch) -> None:
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1")
    monkeypatch.setenv("no_proxy", "localhost,127.0.0.1")

    assert normalize_no_proxy_env() == ()
    assert os.environ["NO_PROXY"] == "localhost,127.0.0.1"
