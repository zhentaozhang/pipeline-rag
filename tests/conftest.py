"""
pytest 共享 fixtures。

统一隔离外部依赖：
- monkeypatch get_chat_client 返回全局 fake 客户端，避免真实 LLM / 网络调用
- 全局单例 + 每测试 reset：规避 `from ... import get_chat_client` 模块级绑定
  首次导入即固定引用的问题
- 队列式响应注入，支持顺序返回多个结果
"""

from __future__ import annotations

import contextlib
import json
from typing import Any

import pytest

# 必须在任何测试模块构造 httpx / AsyncOpenAI 客户端之前净化代理变量：
# 本机 NO_PROXY 常带 `[::1]`，httpx 会把它当 URLPattern 解析并抛
# `InvalidURL: Invalid port: ':1]'`，导致 50 个用例失败 + 1 个模块收集失败。
# 这是环境缺陷而非代码缺陷（断言见 tests/unit/app/common/test_net_env.py）。
from app.common.net import normalize_no_proxy_env

normalize_no_proxy_env()

# 模块级 `from app.common.llm_client import get_chat_client` 会产生各自的绑定，
# 只 patch 源模块无效（能否生效取决于 import 顺序）。这里显式同时 patch 目标模块，
# 保证 fake 隔离不依赖 import 顺序（否则会真调外部 LLM → flaky + 泄漏 key）。
_CHAT_CLIENT_TARGET_MODULES = (
    "app.infra.embedding",
    "app.document.structure.ambiguity",
    "app.rag.channels.vector",
    "app.executors.rag_stream",
    "app.executors.rag",
    "app.executors.quality",
    "app.executors.aggregator_executor",
    "app.orchestrator.supervisor_graph",
    "app.orchestrator.supervisor",
    "app.orchestrator.recommendation",
    "app.orchestrator.guardrails",
)


class FakeCompletions:
    """可编程的 chat.completions mock（全局单例，每测试 reset）。"""

    _instance: FakeCompletions | None = None

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class _Message:
            def __init__(self, content: str) -> None:
                self.content = content

        class _Choices:
            def __init__(self, content: str) -> None:
                self.message = _Message(content)

        class _Completions:
            def __init__(self, owner: FakeCompletions) -> None:
                self._owner = owner

            async def create(self, **kwargs: Any) -> Any:
                record = dict(kwargs)
                record.pop("messages", None)
                self._owner.calls.append({"kwargs": kwargs, "record": record})
                if self._owner._responses:
                    content = self._owner._responses.pop(0)
                elif self._owner._fallback is not None:
                    content = self._owner._fallback(kwargs)
                else:
                    raise AssertionError("fake LLM 未配置任何响应队列，请注入 queue/fallback")
                return type("Resp", (), {"choices": [_Choices(content)]})()

        class _Chat:
            def __init__(self, owner: FakeCompletions) -> None:
                self.completions = _Completions(owner)

        self._client = type("FakeClient", (), {})()
        # 部分调用方会读 base_url（如 ambiguity 里的 dashscope 判断）
        self._client.base_url = "https://fake.local/v1"
        self._client.chat = _Chat(self)
        self._responses: list[str] = []
        self._fallback: Any = None
        self.calls: list[dict[str, Any]] = []

        self._install(monkeypatch)

    def _install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """每次测试重新 patch get_chat_client：源模块 + 各目标模块的绑定。

        目标模块用 `from ... import get_chat_client` 持有独立引用，只 patch 源模块会
        漏掉已在导入期绑定真实客户端的模块（真调 LLM）。显式逐个 patch 消除该依赖。
        """
        import importlib

        import app.common.llm_client as llm_client_mod

        replacement = lambda: self._client  # noqa: E731
        monkeypatch.setattr(llm_client_mod, "get_chat_client", replacement)
        for module_path in _CHAT_CLIENT_TARGET_MODULES:
            try:
                module = importlib.import_module(module_path)
            except Exception:  # 模块不可导入时跳过
                continue
            if hasattr(module, "get_chat_client"):
                monkeypatch.setattr(module, "get_chat_client", replacement, raising=False)

    def reset(self) -> None:
        self._responses.clear()
        self._fallback = None
        self.calls.clear()

    def queue(self, content: str) -> None:
        self._responses.append(content)

    def queue_json(self, obj: dict[str, Any]) -> None:
        self.queue(json.dumps(obj, ensure_ascii=False))

    def set_fallback(self, fn: Any) -> None:
        self._fallback = fn


@pytest.fixture
def fake_llm(monkeypatch: pytest.MonkeyPatch) -> FakeCompletions:
    """全局 fake chat client；每测试重 patch + reset，避免模块级绑定串扰。"""
    if FakeCompletions._instance is None:
        FakeCompletions._instance = FakeCompletions(monkeypatch)
    instance = FakeCompletions._instance
    instance._install(monkeypatch)
    instance.reset()
    return instance


# 单测隔离：默认关闭 JEV 各环节。CI 无 jev-service，若单测依赖本地服务会出现
# "本地过、CI 挂" 的不一致；需要验证 JEV 路径的测试请自行启用对应开关
# （monkeypatch settings.jev.<flag>=True）并 patch app.infra.jev_client.get_jev_client。
_JEV_FEATURE_FLAGS = (
    "guardrail_enabled",
    "intent_detection_enabled",
    "navigation_intent_enabled",
    "citation_verify_enabled",
    "faithfulness_eval_enabled",
    "answer_relevancy_enabled",
    "answer_correctness_enabled",
    "context_precision_enabled",
    "context_recall_enabled",
    "structure_ambiguity_enabled",
    "evidence_sufficiency_enabled",
    "quality_eval_enabled",
    "injection_semantic_enabled",
    "output_semantic_enabled",
    "tool_risk_semantic_enabled",
)


@pytest.fixture(autouse=True)
def _isolate_jev(monkeypatch: pytest.MonkeyPatch) -> None:
    """默认关闭 JEV 各环节开关（单测确定性 / 与 CI 对齐）。"""
    try:
        from app.config import get_settings

        jev = getattr(get_settings(), "jev", None)
    except Exception:
        jev = None
    if jev is not None:
        for flag in _JEV_FEATURE_FLAGS:
            monkeypatch.setattr(jev, flag, False, raising=False)
    yield


@pytest.fixture(autouse=True)
def _reset_circuit_breakers() -> None:
    """每个用例前把熔断器复位到 CLOSED。

    熔断器是进程级单例（`CircuitBreakerRegistry`），而模块在 import 时就持有对象引用。
    没有这个复位，前一个用例打出来的 OPEN 状态会传染到后续用例 —— 表现为
    "单独跑是绿的、整套跑就红"，而且原因藏在别处。
    """
    from app.infra.circuit_breaker import CircuitBreakerRegistry

    CircuitBreakerRegistry.reset_all()
    yield
    CircuitBreakerRegistry.reset_all()


# 进程级基础设施单例。`init_*()` 里都是 `global _xxx` 赋值，monkeypatch 管不到
# 这种模块级副作用：一个用例调 init_es() 装上假客户端后不还原，后续所有走
# KeywordRetrievalChannel 的用例都会拿到它 —— ES 调用抛 AttributeError 被通道
# 吞掉，降级文案与条数都和正常路径不同，表现为"单独跑绿、整套跑红"。
# 已经有这个坑：tests/unit/app/infra/test_es_timeout_wiring.py 曾把 test_engine 的
# notes 从 4 条压到 2 条。统一在用例边界快照+还原，比每个用例自己 try/finally 可靠。
_INFRA_SINGLETONS = (
    ("app.infra.es", "_es"),
    ("app.infra.pg", "_pool"),
    ("app.infra.pg", "_engine"),
    ("app.infra.redis_lease", "_redis"),
    ("app.infra.minio", "_client"),
    ("app.infra.neo4j", "_driver"),
    ("app.infra.jev_client", "_jev_client"),
    ("app.rag.reranker", "_rerank_client"),
)


@pytest.fixture(autouse=True)
def _isolate_infra_singletons() -> None:
    """用例结束后把基础设施模块级单例还原到用例开始前的状态。"""
    import importlib

    saved: list[tuple[object, str, Any]] = []
    for module_name, attr in _INFRA_SINGLETONS:
        try:
            module = importlib.import_module(module_name)
        except Exception:  # 模块导入失败不该让无关用例一起挂
            continue
        saved.append((module, attr, getattr(module, attr, None)))

    yield

    for module, attr, value in saved:
        with contextlib.suppress(Exception):
            setattr(module, attr, value)


# ── JWT 测试密钥：单测不依赖仓库 .env ───────────────────────────────────────
# app/api/admin_auth.py::_signing_key() 对空密钥 fail-closed（见 app/config/security.py），
# 而 JWT_SECRET_KEY 只存在于本地 .env（gitignored）。没有这个 fixture，鉴权用例在
# 任何干净检出上都会以 AuthException/HMAC key must not be empty 失败 —— 这是
# "本地绿、CI 红"的经典来源，而不是密钥配置本身有问题。
# 只 patch 全局 settings 实例的属性：test_settings.py 里直接构造 JWTSettings
# 的用例（断言默认值为空）不受影响。
_TEST_JWT_SECRET = "unit-test-secret-key-0123456789abcdef"


@pytest.fixture(autouse=True)
def _test_jwt_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    """给全局 settings 注入固定 JWT 密钥/口令，消除对 .env 的隐式依赖。"""
    try:
        from app.config import get_settings

        jwt = getattr(get_settings(), "jwt", None)
    except Exception:  # 配置构造失败时让用例自己报错，不在这里吞掉
        jwt = None
    if jwt is not None:
        monkeypatch.setattr(jwt, "secret_key", _TEST_JWT_SECRET, raising=False)
        monkeypatch.setattr(jwt, "admin_password", "unit-test-admin-pass", raising=False)
    yield


# ── .env 污染隔离 ───────────────────────────────────────────────────────────
# `magika`（markitdown 的依赖）在 import 时执行 `dotenv.load_dotenv(find_dotenv())`，
# 把项目 .env 的全部键写进 os.environ。后果：任何 import 过 markitdown 的用例之后，
# `SomeSettings(_env_file=None)` 仍然能读到 .env 的值 —— `_env_file=None` 只关掉
# dotenv 源，管不到已经被写进 os.environ 的键。
# 表现：单独跑 tests/unit/app/config 全绿，和 tests/unit/app/document 一起跑就红
# （test_settings.py 的 *_defaults 断言读到 .env 里的真实部署值）。
# 这里在用例边界快照 + 还原整个 os.environ，把第三方库的 import 副作用挡在用例之外。
@pytest.fixture(autouse=True)
def _isolate_os_environ() -> None:
    """用例结束后还原 os.environ（挡掉 magika/dotenv 这类 import 期副作用）。"""
    import os

    saved = dict(os.environ)
    yield
    if dict(os.environ) == saved:
        return
    os.environ.clear()
    os.environ.update(saved)
