"""LLM 指标记账：token 拆分、cache 命中夹取、调用次数/耗时/成本。"""

from prometheus_client import REGISTRY

from app.observability.llm_metrics import cached_tokens, record_llm_call, record_token_usage


def _sample(name: str, labels: dict[str, str]) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


class TestCachedTokens:
    def test_sdk_style_nested_details(self):
        usage = {"prompt_tokens": 100, "prompt_tokens_details": {"cached_tokens": 64}}
        assert cached_tokens(usage) == 64

    def test_flat_compat_layer(self):
        assert cached_tokens({"cached_tokens": 7}) == 7

    def test_missing_usage_is_zero(self):
        assert cached_tokens(None) == 0
        assert cached_tokens({"prompt_tokens": 10}) == 0


class TestRecordTokenUsage:
    def test_splits_hit_and_miss(self):
        model = "unit-test-model-split"
        record_token_usage(model, prompt_tokens=100, completion_tokens=20, cache_hit=40)
        assert _sample("llm_cache_hit_token_total", {"model": model}) == 40
        assert _sample("llm_cache_miss_token_total", {"model": model}) == 60
        assert _sample("llm_token_total", {"model": model, "token_type": "prompt"}) == 100
        assert _sample("llm_token_total", {"model": model, "token_type": "completion"}) == 20

    def test_cache_hit_is_clamped_to_prompt_tokens(self):
        """上游回传命中数 > prompt 时不能算出 >100% 的命中率。"""
        model = "unit-test-model-clamp"
        record_token_usage(model, prompt_tokens=10, completion_tokens=0, cache_hit=99)
        assert _sample("llm_cache_hit_token_total", {"model": model}) == 10
        assert _sample("llm_cache_miss_token_total", {"model": model}) == 0

    def test_zero_prompt_does_not_touch_cache_counters(self):
        model = "unit-test-model-zero"
        record_token_usage(model, prompt_tokens=0, completion_tokens=3, cache_hit=0)
        assert _sample("llm_cache_hit_token_total", {"model": model}) == 0
        assert _sample("llm_token_total", {"model": model, "token_type": "completion"}) == 3


class TestRecordLlmCall:
    def test_records_count_duration_and_cost(self):
        model = "unit-test-model-call"
        record_llm_call(model, 1500.0, cost_usd=0.25, status="ok")
        assert _sample("llm_call_total", {"model": model, "status": "ok"}) == 1
        assert _sample("llm_call_duration_seconds_count", {"model": model}) == 1
        assert _sample("llm_call_duration_seconds_sum", {"model": model}) == 1.5
        assert round(_sample("llm_cost_total", {"model": model}), 6) == 0.25

    def test_error_status_is_a_separate_series(self):
        model = "unit-test-model-error"
        record_llm_call(model, 10.0, status="error")
        assert _sample("llm_call_total", {"model": model, "status": "error"}) == 1
        # 零成本不打点，避免给每个模型都造一条恒 0 的时间序列
        assert _sample("llm_cost_total", {"model": model}) == 0
