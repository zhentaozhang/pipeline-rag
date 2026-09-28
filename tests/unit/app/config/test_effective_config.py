"""生效配置导出（B1-6）：脱敏 + 扁平化。"""

from __future__ import annotations

from pydantic import BaseModel

from app.config.effective import flatten_settings, redact, summary_lines


class _FakeLlm(BaseModel):
    api_key: str = "sk-1234567890abcd"
    model: str = "deepseek-v4-flash"


class _FakeRag(BaseModel):
    final_top_k: int = 16
    prompt_budget_unit: str = "chars"


class _FakeApp(BaseModel):
    env: str = "development"
    debug: bool = False


class _FakeSettings(BaseModel):
    llm: _FakeLlm = _FakeLlm()
    rag: _FakeRag = _FakeRag()
    app: _FakeApp = _FakeApp()


def test_redact_secret_keeps_last_four() -> None:
    assert redact("api_key", "sk-1234567890abcd") == "*" * 13 + "abcd"
    # 5 字符：保留末 4 位，只遮蔽 1 位
    assert redact("jwt_secret_key", "short") == "*hort"
    # 4 字符以内：全遮蔽
    assert redact("password", "abc") == "***"
    assert redact("password", "") == ""
    assert redact("password", None) is None


def test_redact_non_secret_unchanged() -> None:
    assert redact("model", "deepseek-v4-flash") == "deepseek-v4-flash"
    assert redact("final_top_k", 16) == 16


def test_flatten_settings_nested() -> None:
    flat = flatten_settings(_FakeSettings())
    assert flat["llm.model"] == "deepseek-v4-flash"
    assert flat["rag.final_top_k"] == 16
    assert flat["app.env"] == "development"


def test_flatten_settings_redacts_secrets() -> None:
    flat = flatten_settings(_FakeSettings())
    # 密钥只保留末 4 位，且不含明文前缀
    assert flat["llm.api_key"].endswith("abcd")
    assert "sk-1234567890" not in flat["llm.api_key"]


def test_flatten_settings_no_redact() -> None:
    flat = flatten_settings(_FakeSettings(), redact_secrets=False)
    assert flat["llm.api_key"] == "sk-1234567890abcd"


def test_summary_lines_sorted_and_key_value() -> None:
    lines = summary_lines({"b": 2, "a": 1})
    assert lines == ["a=1", "b=2"]
