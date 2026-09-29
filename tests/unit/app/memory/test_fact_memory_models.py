"""事实记忆的纯函数层（app.memory.models）：解析，不连库。"""

import json

from app.memory.models import (
    FactWriteResult,
    UserFact,
    _affected_rows,
    _norm_category,
    parse_extraction_response,
)


class TestParseExtraction:
    def test_plain_json_array(self):
        raw = json.dumps([{"content": "用户偏好简洁回答", "category": "preference"}])
        facts = parse_extraction_response(raw)
        assert len(facts) == 1
        assert facts[0].content == "用户偏好简洁回答"
        assert facts[0].category == "preference"

    def test_tolerates_code_fence_and_noise(self):
        raw = '好的，结果如下：\n```json\n[{"content": "我在北京工作"}]\n```'
        facts = parse_extraction_response(raw)
        assert [f.content for f in facts] == ["我在北京工作"]

    def test_unknown_category_falls_back_to_fact(self):
        facts = parse_extraction_response(json.dumps([{"content": "随便一句", "category": "??"}]))
        assert facts[0].category == "fact"

    def test_too_short_or_empty_content_is_dropped(self):
        raw = json.dumps([{"content": "短"}, {"content": ""}, {"content": "长度足够的一句话"}])
        assert [f.content for f in parse_extraction_response(raw)] == ["长度足够的一句话"]

    def test_non_list_payload_returns_empty(self):
        assert parse_extraction_response('{"content": "x"}') == []
        assert parse_extraction_response("完全不是 json") == []


class TestModels:
    def test_user_fact_defaults(self):
        fact = UserFact(content="用户是后端工程师")
        assert fact.category == "fact"
        assert fact.source == "model_inferred"

    def test_write_result_defaults_to_zero(self):
        result = FactWriteResult()
        assert (result.inserted, result.superseded, result.duplicates) == (0, 0, 0)

    def test_norm_category(self):
        assert _norm_category(" Preference ") == "preference"
        assert _norm_category("") == "fact"
        assert _norm_category("unknown") == "fact"

    def test_affected_rows(self):
        assert _affected_rows("UPDATE 1") == 1
        assert _affected_rows("DELETE 0") == 0
        assert _affected_rows(None) == 0
        assert _affected_rows("garbage") == 0
