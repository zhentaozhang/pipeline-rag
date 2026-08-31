"""查询画像（app/rag/query_profile.py）：规则分类与结构抽取的口径锁定。

画像驱动融合/闸门选择，分类错会把"编号型"问题送进错误的分支，
因此这里只断言可判定的输入，不测模糊边界。
"""

from app.rag.query_profile import QueryProfile, build_query_profile


class TestKind:
    def test_clause_number_is_exact_id(self):
        profile = build_query_profile("第八条规定了什么")
        assert profile.kind == "exact_id"
        assert profile.structure["clauses"] == ["8"]

    def test_subclause_is_exact_id(self):
        profile = build_query_profile("第 3.2 条怎么规定的")
        assert profile.kind == "exact_id"
        assert profile.structure["subclauses"] == ["3.2"]

    def test_document_name_is_exact_id(self):
        profile = build_query_profile("《员工手册》第5条")
        assert profile.kind == "exact_id"
        assert profile.structure["doc_names"] == ["员工手册"]
        assert profile.structure["clauses"] == ["5"]

    def test_grade_code_is_exact_id(self):
        profile = build_query_profile("P6 员工出差标准")
        assert profile.kind == "exact_id"
        assert profile.structure["grades"] == ["P6"]

    def test_plain_concept_is_conceptual(self):
        profile = build_query_profile("如何理解公司的企业文化与价值观")
        assert profile.kind == "conceptual"
        assert not profile.has_structure

    def test_multiple_connectors_without_structure_is_multi_condition(self):
        profile = build_query_profile("出差和住宿以及餐饮分别怎么报销")
        assert profile.kind == "multi_condition"
        assert profile.need_hop is True

    def test_empty_input_is_conceptual_default(self):
        profile = build_query_profile("   ")
        assert profile == QueryProfile(kind="conceptual")

    def test_one_connector_is_not_multi_condition(self):
        profile = build_query_profile("出差和报销的关系是什么")
        assert profile.kind == "conceptual"


class TestFlags:
    def test_short_concept_needs_rewrite(self):
        profile = build_query_profile("年假怎么算")
        assert profile.need_rewrite is True

    def test_long_concept_does_not_need_rewrite(self):
        profile = build_query_profile("请详细说明公司年假的计算方式和审批流程")
        assert profile.need_rewrite is False

    def test_exact_id_never_needs_rewrite(self):
        profile = build_query_profile("第8条")
        assert profile.need_rewrite is False

    def test_confidence_is_bounded(self):
        for text in ("", "年假怎么算", "第8条", "P6 且 A 类城市以及 M2"):
            assert 0.0 <= build_query_profile(text).confidence <= 1.0


class TestTrace:
    def test_trace_omits_empty_fields(self):
        trace = build_query_profile("年假怎么算").as_trace()
        assert trace["kind"] == "conceptual"
        assert "clauses" not in trace

    def test_trace_keeps_structure(self):
        trace = build_query_profile("《员工手册》第5条").as_trace()
        assert trace["doc_names"] == ["员工手册"]
        assert trace["clauses"] == ["5"]
