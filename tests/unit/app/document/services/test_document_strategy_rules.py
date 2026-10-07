"""切块策略推荐规则（app.document.services.document_strategy_rules）：纯函数，不落库。

这里锁定的是"规则口径"而不是实现细节：父块只二选一、子块永远有 recursive 兜底、
LLM 步骤受开关约束。任何一条变了都应该先改这里的断言。
"""

from app.document.services import document_strategy_rules as rules


class TestParentPipeline:
    def test_uses_structure_when_headings_are_enough(self):
        rec = rules.build_recommendation(
            content_quality_level=2,
            file_type=1,
            char_count=1000,
            heading_count=3,
            max_depth=2,
        )
        parent = [s for s in rec.steps if s.pipeline_type == rules.PIPELINE_PARENT]
        assert [s.strategy_type for s in parent] == [rules.STRATEGY_STRUCTURE]

    def test_falls_back_to_recursive_without_structure_signal(self):
        rec = rules.build_recommendation(
            content_quality_level=2,
            file_type=1,
            char_count=1000,
            heading_count=0,
            max_depth=0,
        )
        parent = [s for s in rec.steps if s.pipeline_type == rules.PIPELINE_PARENT]
        assert [s.strategy_type for s in parent] == [rules.STRATEGY_RECURSIVE]

    def test_structure_needs_supported_file_type(self):
        # file_type=4（TXT 之外的口径）不在 STRUCTURE_SUITABLE_FILE_TYPES 里，
        # 标题再多也不走结构切块。
        rec = rules.build_recommendation(
            content_quality_level=2,
            file_type=4,
            char_count=1000,
            heading_count=10,
            max_depth=5,
        )
        parent = [s for s in rec.steps if s.pipeline_type == rules.PIPELINE_PARENT]
        assert parent[0].strategy_type == rules.STRATEGY_RECURSIVE


class TestChildPipeline:
    def test_recursive_fallback_is_always_last(self):
        rec = rules.build_recommendation(
            content_quality_level=1,
            file_type=1,
            char_count=5000,
            heading_count=1,
            max_depth=0,
            llm_switch_enabled=True,
        )
        child = [s for s in rec.steps if s.pipeline_type == rules.PIPELINE_CHILD]
        assert child[-1].strategy_type == rules.STRATEGY_RECURSIVE
        assert child[-1].strategy_role == rules.ROLE_FALLBACK

    def test_low_quality_long_doc_gets_llm_primary(self):
        rec = rules.build_recommendation(
            content_quality_level=1,
            file_type=1,
            char_count=5000,
            heading_count=1,
            max_depth=0,
            llm_switch_enabled=True,
        )
        child = [s for s in rec.steps if s.pipeline_type == rules.PIPELINE_CHILD]
        assert [s.strategy_type for s in child] == [
            rules.STRATEGY_LLM,
            rules.STRATEGY_RECURSIVE,
        ]

    def test_switch_off_drops_llm_and_does_not_shift_to_semantic(self):
        # 关掉 LLM 开关后不会顺移成 semantic：semantic 还有自己的字数/标题门。
        rec = rules.build_recommendation(
            content_quality_level=1,
            file_type=1,
            char_count=600,
            heading_count=1,
            max_depth=0,
            llm_switch_enabled=False,
        )
        child = [s for s in rec.steps if s.pipeline_type == rules.PIPELINE_CHILD]
        assert [s.strategy_type for s in child] == [rules.STRATEGY_RECURSIVE]

    def test_long_doc_with_headings_gets_semantic_primary(self):
        rec = rules.build_recommendation(
            content_quality_level=2,
            file_type=1,
            char_count=2000,
            heading_count=3,
            max_depth=2,
            llm_switch_enabled=True,
        )
        child = [s for s in rec.steps if s.pipeline_type == rules.PIPELINE_CHILD]
        assert [s.strategy_type for s in child] == [
            rules.STRATEGY_SEMANTIC,
            rules.STRATEGY_RECURSIVE,
        ]


class TestShouldRecommend:
    def test_llm_requires_low_quality_and_500_chars(self):
        assert rules.should_recommend_llm(1, 500, switch_enabled=True) is True
        assert rules.should_recommend_llm(1, 499, switch_enabled=True) is False
        assert rules.should_recommend_llm(2, 5000, switch_enabled=True) is False

    def test_llm_switch_off_always_false(self):
        assert rules.should_recommend_llm(1, 9999, switch_enabled=False) is False

    def test_semantic_is_the_second_choice_only(self):
        assert rules.should_recommend_semantic(
            llm_recommended=False, char_count=1000, heading_count=2
        )
        assert not rules.should_recommend_semantic(
            llm_recommended=True, char_count=1000, heading_count=2
        )


class TestRecommendationShape:
    def test_snapshot_is_stable_and_machine_readable(self):
        rec = rules.build_recommendation(
            content_quality_level=2,
            file_type=1,
            char_count=1000,
            heading_count=3,
            max_depth=2,
        )
        assert rec.snapshot == "PARENT:1;CHILD:3,2"

    def test_reason_text_never_empty(self):
        rec = rules.build_recommendation(
            content_quality_level=3,
            file_type=9,
            char_count=10,
            heading_count=0,
            max_depth=0,
        )
        assert rec.reason_text
        assert all(step.recommend_reason for step in rec.steps)
