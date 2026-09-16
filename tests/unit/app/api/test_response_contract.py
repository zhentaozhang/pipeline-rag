"""
API 契约门禁测试

三个层次：

1. `ApiEnvelope` / `ApiResponse` 结构一致——信封的 pydantic 表达必须与
   `ApiResponse.ok/fail` 实际产出的字典同形，否则 `response_model` 会开始拒绝
   真实响应（FastAPI 默认 `response_model` 会做校验+裁剪）。
2. OpenAPI 完备性——每个端点都必须为 200 声明真实 schema。历史上 75 个端点
   全是空 schema，等于把契约交给前端手写。
3. 端点返回形态——除 SSE / Prometheus 这类非 JSON 端点外，业务端点必须走
   `ApiResponse.ok/fail`，不允许手写裸 dict（`stage_benchmarks` 曾是裸 dict）。
"""

from __future__ import annotations

import pytest

from app.api.schemas.response import ApiEnvelope, ApiResponse

# 响应体不是 `{code,data,message}` JSON 信封的端点（流式 / 文本格式 / 探针）。
NON_ENVELOPE_PATHS = {
    ("GET", "/metrics"),  # Prometheus 文本格式
    ("POST", "/api/chat/stream"),  # SSE
    ("GET", "/"),  # 服务信息，K8s/Docker 探测用，刻意保持极简
}

# 健康探针的 payload 由 app/infra/health.py 手工构造，不走信封，
# 但有各自的 response_model（见 app/api/schemas/health.py）。
HEALTH_PATHS = {
    ("GET", "/health"),
    ("GET", "/health/readiness"),
    ("GET", "/health/liveness"),
    ("GET", "/health/startup"),
    ("GET", "/health/dependencies"),
}


def test_ok_envelope_matches_model() -> None:
    payload = ApiResponse.ok(data={"a": 1}, message="ok")
    model = ApiEnvelope[dict].model_validate(payload)
    assert model.code == 0
    assert model.data == {"a": 1}
    assert model.message == "ok"
    assert model.model_dump() == payload


def test_ok_defaults_to_null_data_and_message() -> None:
    payload = ApiResponse.ok()
    assert payload == {"code": 0, "data": None, "message": None}
    model = ApiEnvelope[None].model_validate(payload)
    assert model.model_dump() == payload


def test_fail_envelope_matches_model() -> None:
    payload = ApiResponse.fail("boom", code=-404)
    assert payload == {"code": -404, "data": None, "message": "boom"}
    model = ApiEnvelope[None].model_validate(payload)
    assert model.code == -404
    assert model.data is None
    assert model.message == "boom"


def test_envelope_keys_are_not_camelized() -> None:
    """信封三个键都是单词，`to_camel` 不应改动它们。"""
    assert set(ApiEnvelope[None].model_fields) == {"code", "data", "message"}
    assert ApiEnvelope[None](code=0).model_dump(by_alias=True) == {
        "code": 0,
        "data": None,
        "message": None,
    }


@pytest.fixture(scope="module")
def openapi_spec() -> dict:
    from app.main import create_app

    return create_app().openapi()


def test_every_endpoint_declares_response_schema(openapi_spec: dict) -> None:
    """200 响应必须要么有 JSON schema，要么显式声明了非 JSON content type。

    没有这条门禁时，新增端点很容易忘记 `response_model`——它不会报错，
    只会让 OpenAPI 里悄悄多一个空 schema。
    """
    missing: list[str] = []
    for path, operations in openapi_spec["paths"].items():
        for method, operation in operations.items():
            content = operation.get("responses", {}).get("200", {}).get("content", {})
            declared = any(
                media.get("schema") or media_type != "application/json"
                for media_type, media in content.items()
            )
            if not declared:
                missing.append(f"{method.upper()} {path}")
    assert not missing, "以下端点没有声明响应结构: " + ", ".join(sorted(missing))


def test_business_endpoints_use_envelope(openapi_spec: dict) -> None:
    """除白名单外，端点 200 响应必须引用 `ApiEnvelope`。"""
    offenders: list[str] = []
    for path, operations in openapi_spec["paths"].items():
        for method, operation in operations.items():
            key = (method.upper(), path)
            if key in NON_ENVELOPE_PATHS or key in HEALTH_PATHS:
                continue
            schema = (
                operation.get("responses", {})
                .get("200", {})
                .get("content", {})
                .get("application/json", {})
                .get("schema", {})
            )
            ref = schema.get("$ref", "")
            if "ApiEnvelope" not in ref:
                offenders.append(f"{key[0]} {path} -> {schema}")
    assert not offenders, "以下端点未使用 ApiEnvelope: " + "; ".join(sorted(offenders))


def test_health_endpoints_declare_models(openapi_spec: dict) -> None:
    """健康探针虽然不走信封，但也必须有显式模型（不允许空 schema）。"""
    for method, path in HEALTH_PATHS:
        schema = (
            openapi_spec["paths"][path][method.lower()]
            .get("responses", {})
            .get("200", {})
            .get("content", {})
            .get("application/json", {})
            .get("schema", {})
        )
        assert "$ref" in schema, f"{method} {path} 缺少 response_model"


def test_no_bare_dict_return_in_envelope_endpoints() -> None:
    """扫描端点源码：不允许 `return {"code": ...}` 手写信封。

    `ApiResponse` 是唯一的构造入口——手写字典会在字段改名/新增时静默漂移。
    """
    import ast
    import pathlib

    offenders: list[str] = []
    for file in sorted(pathlib.Path("app/api").glob("*.py")):
        tree = ast.parse(file.read_text())
        for node in ast.walk(tree):
            if not isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)):
                continue
            is_route = any(
                isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute)
                for d in node.decorator_list
            )
            if not is_route:
                continue
            for sub in ast.walk(node):
                if not isinstance(sub, ast.Return) or not isinstance(sub.value, ast.Dict):
                    continue
                keys = {k.value for k in sub.value.keys if isinstance(k, ast.Constant)}
                if "code" in keys:
                    offenders.append(f"{file}:{sub.lineno} {node.name}")
    assert not offenders, "端点直接返回手写信封: " + "; ".join(offenders)
