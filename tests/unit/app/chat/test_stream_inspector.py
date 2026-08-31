"""SSE 块解析（app.chat.stream_inspector）：只看不发，累积正文/错误/用量。"""

import json

import pytest

from app.chat.stream_inspector import consume_usage_metadata, inspect_chunk


class _State:
    def __init__(self):
        self.full_answer: list[str] = []
        self.last_error_message = ""
        self.turn_failed = False


class _Task:
    def __init__(self):
        self.usage: list[tuple[int, int]] = []
        self.cache_hits: list[int] = []

    def add_token_usage(self, prompt: int, completion: int, cache_hit: int = 0) -> None:
        self.usage.append((prompt, completion))
        self.cache_hits.append(cache_hit)


def _chunk(payload: dict) -> str:
    return "data: " + json.dumps(payload)


class TestInspectChunk:
    def test_text_appends_and_returns_type(self):
        state = _State()
        assert (
            inspect_chunk(_chunk({"type": "text", "content": "你好"}), task=_Task(), state=state)
            == "text"
        )
        assert state.full_answer == ["你好"]

    def test_dict_content_is_unwrapped(self):
        state = _State()
        inspect_chunk(
            _chunk({"type": "text", "content": {"content": "嵌套"}}), task=_Task(), state=state
        )
        assert state.full_answer == ["嵌套"]

    @pytest.mark.parametrize("ev_type", ["clear_answer", "review"])
    def test_clear_signals_wipe_answer(self, ev_type):
        state = _State()
        state.full_answer.append("旧内容")
        inspect_chunk(_chunk({"type": ev_type}), task=_Task(), state=state)
        assert state.full_answer == []

    def test_error_marks_failed_and_keeps_message(self):
        state = _State()
        state.full_answer.append("半截回答")
        inspect_chunk(_chunk({"type": "error", "content": "模型超时"}), task=_Task(), state=state)
        assert state.turn_failed is True
        assert state.last_error_message == "模型超时"
        assert state.full_answer == ["模型超时"]

    def test_malformed_chunk_is_swallowed(self):
        state = _State()
        assert inspect_chunk("data: {oops", task=_Task(), state=state) is None
        assert state.full_answer == []

    def test_missing_type_returns_none(self):
        state = _State()
        assert inspect_chunk(_chunk({"content": "x"}), task=_Task(), state=state) is None


class TestConsumeUsageMetadata:
    def test_accumulates_tokens(self):
        task = _Task()
        consume_usage_metadata(
            _chunk({"type": "text", "usage_metadata": {"input_tokens": 12, "output_tokens": 3}}),
            task=task,
        )
        assert task.usage == [(12, 3)]
        # 没有 input_token_details 时命中数按 0 记（不是"命中 12"）
        assert task.cache_hits == [0]

    def test_usage_metadata_cache_read_is_forwarded(self):
        """LangChain usage_metadata.input_token_details.cache_read 要进缓存命中口径。"""
        task = _Task()
        consume_usage_metadata(
            _chunk(
                {
                    "type": "text",
                    "usage_metadata": {
                        "input_tokens": 100,
                        "output_tokens": 5,
                        "input_token_details": {"cache_read": 80},
                    },
                }
            ),
            task=task,
        )
        assert task.usage == [(100, 5)]
        assert task.cache_hits == [80]

    def test_chunk_without_usage_is_ignored(self):
        task = _Task()
        consume_usage_metadata(_chunk({"type": "text", "content": "x"}), task=task)
        assert task.usage == []

    def test_broken_usage_chunk_does_not_raise(self):
        task = _Task()
        consume_usage_metadata('data: {"usage_metadata": broken}', task=task)
        assert task.usage == []
