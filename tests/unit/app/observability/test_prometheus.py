"""`/metrics` 暴露层：鉴权、回环放行、多进程聚合。

补测动机（第四轮 P1）：`app/observability/prometheus.py` 是新增文件，覆盖率 0%，
但它正好是「公网裸奔 + 4 worker 指标只有 1/4」两个生产问题的唯一收敛点。
"""

from __future__ import annotations

import types

import pytest
from starlette.requests import Request

from app.observability import prometheus


def _make_request(
    *,
    host: str | None = "127.0.0.1",
    headers: dict[str, str] | None = None,
    query: str = "",
) -> Request:
    raw_headers = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/metrics",
        "raw_path": b"/metrics",
        "query_string": query.encode(),
        "headers": raw_headers,
        "client": (host, 12345) if host is not None else None,
        "scheme": "http",
        "server": ("testserver", 80),
    }
    return Request(scope)


class TestMultiprocDir:
    def test_upper_case_wins(self, monkeypatch):
        monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", "/tmp/upper")
        monkeypatch.delenv("prometheus_multiproc_dir", raising=False)
        assert prometheus._multiproc_dir() == "/tmp/upper"

    def test_lower_case_fallback(self, monkeypatch):
        """prometheus_client 自己认小写名字，两者都得支持"""
        monkeypatch.delenv("PROMETHEUS_MULTIPROC_DIR", raising=False)
        monkeypatch.setenv("prometheus_multiproc_dir", "/tmp/lower")
        assert prometheus._multiproc_dir() == "/tmp/lower"

    def test_empty_means_disabled(self, monkeypatch):
        monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", "")
        monkeypatch.delenv("prometheus_multiproc_dir", raising=False)
        assert prometheus._multiproc_dir() is None


class TestAuthorization:
    def test_bearer_header(self):
        req = _make_request(headers={"Authorization": "Bearer s3cret"})
        assert prometheus._authorized(req, "s3cret") is True

    def test_bearer_case_insensitive_scheme(self):
        req = _make_request(headers={"Authorization": "bearer s3cret"})
        assert prometheus._authorized(req, "s3cret") is True

    def test_query_token(self):
        req = _make_request(query="token=s3cret")
        assert prometheus._authorized(req, "s3cret") is True

    def test_header_preferred_over_query(self):
        req = _make_request(headers={"Authorization": "Bearer right"}, query="token=wrong")
        assert prometheus._authorized(req, "right") is True

    def test_missing_credentials(self):
        assert prometheus._authorized(_make_request(), "s3cret") is False

    def test_wrong_token(self):
        req = _make_request(headers={"Authorization": "Bearer nope"})
        assert prometheus._authorized(req, "s3cret") is False

    def test_empty_expected_never_matches(self):
        """expected 为空时不能因为 supplied 也为空而放行"""
        assert prometheus._authorized(_make_request(), "") is False

    def test_non_bearer_scheme_ignored(self):
        req = _make_request(headers={"Authorization": "Basic s3cret"})
        assert prometheus._authorized(req, "s3cret") is False


class TestLoopback:
    @pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost", "testclient"])
    def test_loopback_hosts(self, host):
        assert prometheus._is_loopback(host) is True

    @pytest.mark.parametrize("host", ["10.0.0.5", "203.0.113.7", "", None])
    def test_non_loopback_hosts(self, host):
        assert prometheus._is_loopback(host) is False


class TestMetricsResponse:
    def test_token_configured_and_provided(self, monkeypatch):
        monkeypatch.setattr(prometheus, "get_settings", lambda: _settings(metrics_auth_token="tk"))
        req = _make_request(host="203.0.113.7", headers={"Authorization": "Bearer tk"})
        resp = prometheus.metrics_response(req)
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/plain")

    def test_token_configured_but_wrong(self, monkeypatch):
        monkeypatch.setattr(prometheus, "get_settings", lambda: _settings(metrics_auth_token="tk"))
        req = _make_request(host="127.0.0.1")  # 本机也要验 token
        resp = prometheus.metrics_response(req)
        assert resp.status_code == 403
        assert b"forbidden" in resp.body

    def test_no_token_local_allowed(self, monkeypatch):
        monkeypatch.setattr(prometheus, "get_settings", lambda: _settings(metrics_auth_token=""))
        req = _make_request(host="127.0.0.1")
        resp = prometheus.metrics_response(req)
        assert resp.status_code == 200

    def test_no_token_remote_rejected(self, monkeypatch):
        """未配 token 且非本机：403，避免 /metrics 公网裸奔"""
        monkeypatch.setattr(prometheus, "get_settings", lambda: _settings(metrics_auth_token=""))
        req = _make_request(host="203.0.113.7")
        resp = prometheus.metrics_response(req)
        assert resp.status_code == 403
        assert b"APP_METRICS_AUTH_TOKEN" in resp.body

    def test_client_none_treated_as_remote(self, monkeypatch):
        monkeypatch.setattr(prometheus, "get_settings", lambda: _settings(metrics_auth_token=""))
        req = _make_request(host=None)
        resp = prometheus.metrics_response(req)
        assert resp.status_code == 403


class TestRenderMetrics:
    def test_default_registry_when_no_multiproc(self, monkeypatch):
        monkeypatch.delenv("PROMETHEUS_MULTIPROC_DIR", raising=False)
        monkeypatch.delenv("prometheus_multiproc_dir", raising=False)
        body = prometheus.render_metrics()
        assert isinstance(body, bytes)
        assert b"# HELP" in body

    def test_uses_multiprocess_collector(self, monkeypatch, tmp_path):
        """目录存在时必须走 MultiProcessCollector，而不是只读本进程注册表。

        用替身类而不是包住真实实现：真实实现空目录也能跑，但它内部按模块级名字
        自引用（`MultiProcessCollector._read_metrics`），包一层就破坏了这个解析。
        """
        monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(tmp_path))
        monkeypatch.delenv("prometheus_multiproc_dir", raising=False)
        called: list[object] = []

        import prometheus_client

        class _StubCollector:
            def __init__(self, registry, *args, **kwargs):
                called.append(registry)

            def collect(self):
                return iter(())

        monkeypatch.setattr(prometheus_client.multiprocess, "MultiProcessCollector", _StubCollector)
        body = prometheus.render_metrics()
        assert isinstance(body, bytes)
        assert len(called) == 1

    def test_missing_dir_falls_back_to_default_registry(self, monkeypatch, tmp_path):
        monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(tmp_path / "nope"))
        monkeypatch.delenv("prometheus_multiproc_dir", raising=False)
        body = prometheus.render_metrics()
        assert b"# HELP" in body


def _settings(*, metrics_auth_token: str) -> types.SimpleNamespace:
    return types.SimpleNamespace(app=types.SimpleNamespace(metrics_auth_token=metrics_auth_token))
