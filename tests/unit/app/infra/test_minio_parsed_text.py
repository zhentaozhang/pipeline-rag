"""解析文本对象键：`MINIO_PARSED_TEXT_PREFIX` 接线与历史键回退。

补测动机：`MINIO_PARSED_TEXT_PREFIX` 长期声明但零读取——4 处调用点各自写死
`f"{doc_id}/parsed.txt"`，解析文本因此落在 bucket 根目录，与原始文件的
`rag/document` 前缀分居两处。收口成 `parsed_text_object_name()` 之后，
键规则变成了可配置项，必须有用例锁住三件事：

1. 前缀参与拼接（改 .env 真的生效）；
2. 前缀为空/带斜杠时不会拼出 `//` 或前导斜杠；
3. 读侧遇到"老对象"（无前缀键）要能回退，而不是直接报错。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from app.infra import minio as mod

DOC_ID = "doc-abc"


def _settings(prefix: str) -> SimpleNamespace:
    return SimpleNamespace(minio=SimpleNamespace(parsed_text_prefix=prefix))


class _MissingObject(Exception):
    """模拟 minio.error.S3Error：带 code 属性。"""

    def __init__(self, code: str) -> None:
        super().__init__(f"S3 error: {code}")
        self.code = code


class TestParsedTextObjectName:
    def test_default_prefix_is_prepended(self, monkeypatch):
        monkeypatch.setattr(mod, "settings", _settings("rag/parsed-text"))
        assert mod.parsed_text_object_name(DOC_ID) == f"rag/parsed-text/{DOC_ID}/parsed.txt"

    @pytest.mark.parametrize(
        "prefix",
        ["rag/parsed-text/", "/rag/parsed-text", "/rag/parsed-text/"],
    )
    def test_stray_slashes_are_stripped(self, monkeypatch, prefix):
        """前缀写成 '/x/' 时不能拼出 '//x//doc/...'：运维手改 .env 很常见"""
        monkeypatch.setattr(mod, "settings", _settings(prefix))
        assert mod.parsed_text_object_name(DOC_ID) == f"rag/parsed-text/{DOC_ID}/parsed.txt"

    @pytest.mark.parametrize("prefix", ["", "   ", "/", "//"])
    def test_empty_prefix_falls_back_to_bucket_root(self, monkeypatch, prefix):
        """显式清空前缀 = 保持历史行为（落在 bucket 根），不能拼出前导斜杠"""
        monkeypatch.setattr(mod, "settings", _settings(prefix))
        assert mod.parsed_text_object_name(DOC_ID) == f"{DOC_ID}/parsed.txt"

    def test_missing_attribute_falls_back_to_declared_default(self, monkeypatch):
        """settings 缺该字段时（老配置/测试替身）不能抛，且取 Settings 声明值而非空串。

        旧行为是 getattr(..., "") 退化成空前缀 → 对象落到 bucket 根。那会让"老配置
        读不到新写入的对象"。现在由 cfg() 回落到 MinioSettings.parsed_text_prefix。
        """
        from app.config import get_settings

        monkeypatch.setattr(mod, "settings", SimpleNamespace(minio=SimpleNamespace()))
        expected_prefix = get_settings().minio.parsed_text_prefix
        assert mod.parsed_text_object_name(DOC_ID) == f"{expected_prefix}/{DOC_ID}/parsed.txt"

    def test_legacy_name_ignores_prefix(self, monkeypatch):
        monkeypatch.setattr(mod, "settings", _settings("rag/parsed-text"))
        assert mod.legacy_parsed_text_object_name(DOC_ID) == f"{DOC_ID}/parsed.txt"


class TestDownloadParsedText:
    @pytest.fixture
    def calls(self, monkeypatch) -> list[str]:
        recorded: list[str] = []

        async def _fake_download(object_name: str) -> bytes:
            recorded.append(object_name)
            return b"payload:" + object_name.encode()

        monkeypatch.setattr(mod, "download_bytes", _fake_download)
        monkeypatch.setattr(mod, "settings", _settings("rag/parsed-text"))
        return recorded

    async def test_uses_prefixed_key_first(self, calls):
        data = await mod.download_parsed_text(DOC_ID)
        assert calls == [f"rag/parsed-text/{DOC_ID}/parsed.txt"]
        assert data == f"payload:rag/parsed-text/{DOC_ID}/parsed.txt".encode()

    async def test_falls_back_to_legacy_key_when_object_missing(self, monkeypatch):
        """线上已有一批 bucket 根下的老对象，读侧必须能回退"""
        recorded: list[str] = []

        async def _fake_download(object_name: str) -> bytes:
            recorded.append(object_name)
            if object_name.startswith("rag/"):
                raise _MissingObject("NoSuchKey")
            return b"legacy-bytes"

        monkeypatch.setattr(mod, "download_bytes", _fake_download)
        monkeypatch.setattr(mod, "settings", _settings("rag/parsed-text"))

        assert await mod.download_parsed_text(DOC_ID) == b"legacy-bytes"
        assert recorded == [f"rag/parsed-text/{DOC_ID}/parsed.txt", f"{DOC_ID}/parsed.txt"]

    async def test_file_not_found_also_triggers_fallback(self, monkeypatch):
        recorded: list[str] = []

        async def _fake_download(object_name: str) -> bytes:
            recorded.append(object_name)
            if object_name.startswith("rag/"):
                raise FileNotFoundError(object_name)
            return b"ok"

        monkeypatch.setattr(mod, "download_bytes", _fake_download)
        monkeypatch.setattr(mod, "settings", _settings("rag/parsed-text"))

        assert await mod.download_parsed_text(DOC_ID) == b"ok"
        assert len(recorded) == 2

    @pytest.mark.parametrize(
        "exc",
        [
            _MissingObject("AccessDenied"),
            _MissingObject("InternalError"),
            ConnectionError("network down"),
            RuntimeError("circuit open"),
        ],
    )
    async def test_real_failures_propagate_without_fallback(self, monkeypatch, exc):
        """鉴权/网络/熔断不能当作"对象不存在"，否则会被静默当成空文本"""
        recorded: list[str] = []

        async def _fake_download(object_name: str) -> bytes:
            recorded.append(object_name)
            raise exc

        monkeypatch.setattr(mod, "download_bytes", _fake_download)
        monkeypatch.setattr(mod, "settings", _settings("rag/parsed-text"))

        with pytest.raises(type(exc)):
            await mod.download_parsed_text(DOC_ID)
        assert len(recorded) == 1, "非 NoSuchKey 不应再试第二个键"

    async def test_no_double_attempt_when_prefix_empty(self, monkeypatch):
        """前缀为空时 primary == legacy，不能对同一个键请求两次"""
        recorded: list[str] = []

        async def _fake_download(object_name: str) -> bytes:
            recorded.append(object_name)
            raise _MissingObject("NoSuchKey")

        monkeypatch.setattr(mod, "download_bytes", _fake_download)
        monkeypatch.setattr(mod, "settings", _settings(""))

        with pytest.raises(_MissingObject):
            await mod.download_parsed_text(DOC_ID)
        assert recorded == [f"{DOC_ID}/parsed.txt"]


class TestIsObjectMissing:
    @pytest.mark.parametrize("code", ["NoSuchKey", "NoSuchObject", "NoSuchBucket"])
    def test_s3_missing_codes(self, code: str):
        assert mod._is_object_missing(_MissingObject(code)) is True

    def test_file_not_found(self):
        assert mod._is_object_missing(FileNotFoundError("x")) is True

    @pytest.mark.parametrize(
        "exc",
        [_MissingObject("AccessDenied"), ValueError("bad"), ConnectionError("down")],
    )
    def test_other_errors_are_not_missing(self, exc: Any):
        assert mod._is_object_missing(exc) is False
