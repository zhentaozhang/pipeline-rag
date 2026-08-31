"""查询归一化（app/rag/query_canonical.py）：只做减法，不做同义替换。"""

from app.rag.query_canonical import canonicalize_query


class TestStripNoise:
    def test_strips_leading_polite_prefix(self):
        assert canonicalize_query("请问 年假怎么计算") == "年假怎么计算"

    def test_strips_stacked_prefixes(self):
        assert canonicalize_query("你好，请问帮我 查一下年假") == "查一下年假"

    def test_normalizes_step_numeral(self):
        assert canonicalize_query("请问第八条怎么规定") == "第8条怎么规定"

    def test_collapses_whitespace(self):
        assert canonicalize_query("年假   怎么   计算") == "年假 怎么 计算"


class TestDoNotOverStrip:
    def test_keeps_meaningful_word_starting_with_qing(self):
        """「请柬」「请示」是实义词，不能被当作客套前缀砍掉。"""
        assert canonicalize_query("请示流程是什么") == "请示流程是什么"

    def test_falls_back_when_stripping_leaves_too_little(self):
        assert canonicalize_query("请问") == "请问"

    def test_empty_input(self):
        assert canonicalize_query("") == ""
        assert canonicalize_query(None) == ""  # type: ignore[arg-type]

    def test_does_not_replace_synonyms(self):
        """同义替换会改变语义位置，破坏向量通道"按原话召回"。"""
        assert canonicalize_query("房费能报多少") == "房费能报多少"
