"""common 文本规模估算：CJK 感知的 token 近似口径（纯计算，零依赖）。"""

from app.common.tokens import estimate_cjk_tokens


class TestEstimateCjkTokens:
    def test_empty_text_is_zero(self):
        assert estimate_cjk_tokens("") == 0

    def test_cjk_counts_about_two_thirds(self):
        # 11 个汉字 → 11 / 1.5 = 7.33 → 7
        assert estimate_cjk_tokens("企业知识库问答系统测试") == 7

    def test_ascii_counts_about_quarter(self):
        # 100 个 ASCII 字符 → 25，与 PromptAssemblyService._estimate_tokens 的既有断言一致
        assert estimate_cjk_tokens("a" * 100) == 25

    def test_mixed_text_is_between_the_two_extremes(self):
        text = "abc企业"
        ascii_only = estimate_cjk_tokens("abcde")
        cjk_only = estimate_cjk_tokens("企业知识库")
        assert ascii_only <= estimate_cjk_tokens(text) <= cjk_only

    def test_stateless_and_idempotent(self):
        assert estimate_cjk_tokens("混合 text 123") == estimate_cjk_tokens("混合 text 123")
