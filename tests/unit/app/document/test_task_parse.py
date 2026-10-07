"""Celery 任务 `document.parse`（Step 1：解析 → 存 parsed.txt → 回写文档状态）。

补测动机（第四轮 P1）：`app/document/tasks/_parse.py` 207 行 8% 覆盖。
它是文档流水线的入口，此前没有任何测试——"解析空文本必须失败"、
"解析失败要回写 failed 并返回而非抛" 这两条关键语义都靠人肉保证。
"""

from __future__ import annotations

from typing import Any

import pytest

from app.common.enums import DocumentPipelineStageEnum, DocumentTaskStatusEnum
from app.document.tasks import _parse as mod
from app.infra.minio import parsed_text_object_name

DOC_ID = "doc-1"
TASK_ID = "task-1"
# 对象键由 MINIO_PARSED_TEXT_PREFIX 决定，不能写死 `{doc_id}/parsed.txt`
EXPECTED_TEXT_KEY = parsed_text_object_name(DOC_ID)


class _ParseResult:
    def __init__(self, text: str | None = "正文内容", nodes: list[Any] | None = None):
        self.text = text
        self.nodes = nodes or []
        self.metadata: dict[str, Any] = {"k": "v"}
        self.file_type = 1
        self.char_count = len(text or "")
        self.token_count = len(text or "")
        self.structure_level = 2
        self.content_quality_level = 3


class _Session:
    def __init__(self) -> None:
        self.executed: list[Any] = []

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False

    def begin(self) -> _Session:
        return self

    async def execute(self, stmt: Any) -> _Rows:
        self.executed.append(stmt)
        return _Rows()


class _Rows:
    """标量查询替身：`scalar_one_or_none()` 一律返回 None（文档行不存在）"""

    def scalar_one_or_none(self) -> None:
        return None


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """把 _parse 的外部依赖全部替换成记录器，返回可断言的记录容器"""
    rec: dict[str, Any] = {
        "logs": [],
        "status": [],
        "pipeline": [],
        "failed": [],
        "uploaded": [],
        "saved_nodes": [],
        "sessions": [],
        "strategy_calls": [],
    }

    def _save_log(doc_id, task_id, stage, event, level, operator, operator_name, message, detail):
        rec["logs"].append(
            {"doc_id": doc_id, "stage": stage, "event": event, "message": message, "detail": detail}
        )

    monkeypatch.setattr(mod, "_save_log", _save_log)
    monkeypatch.setattr(
        mod, "_record_task", lambda *a, **k: rec.setdefault("recorded", []).append(a)
    )
    monkeypatch.setattr(
        mod, "_update_task_status", lambda task_id, status: rec["status"].append(status)
    )
    monkeypatch.setattr(
        mod, "_update_pipeline_stage", lambda doc_id, stage: rec["pipeline"].append(stage)
    )
    monkeypatch.setattr(
        mod,
        "_task_failed",
        lambda task_self, doc_id, stage, message, exc: rec["failed"].append(
            {
                "doc_id": doc_id,
                "stage": stage,
                "message": message,
                "error": str(exc),
                "exc": exc,
            }
        ),
    )

    def _get_session() -> _Session:
        session = _Session()
        rec["sessions"].append(session)
        return session

    monkeypatch.setattr(mod, "_get_mysql_session", _get_session)

    # run_async：直接同步驱动协程，避免真的起事件循环
    import asyncio

    monkeypatch.setattr(mod, "run_async", lambda coro: asyncio.run(coro))

    # minio：必须改真模块的属性。用 sys.modules 塞 SimpleNamespace 不行——
    # 函数体里 `from app.infra.minio import upload_file` 会因 sys.modules 条目不是
    # 真模块而走重新导入，拿到的是原函数。
    import app.infra.minio as minio_mod

    monkeypatch.setattr(minio_mod, "download_bytes", lambda path: _async_value(b"raw-bytes"))
    monkeypatch.setattr(
        minio_mod,
        "upload_file",
        lambda key, local, ctype="application/octet-stream": _record_upload(rec, key, ctype),
    )

    import app.document.services.document_structure_node_service as node_mod

    monkeypatch.setattr(
        node_mod,
        "save_nodes",
        lambda session, doc_id, task_id, nodes: _record_nodes(rec, doc_id, task_id, nodes),
    )

    # 策略推荐 / 自动确认：失败不影响主流程，但成功路径要能被断言
    import app.document.services.document_async_service as async_mod
    import app.document.services.document_strategy_service as strategy_mod

    monkeypatch.setattr(
        strategy_mod, "recommend_strategy", lambda *a, **k: _record_strategy(rec, "recommend")
    )
    monkeypatch.setattr(
        strategy_mod, "confirm_strategy", lambda *a, **k: _record_strategy(rec, "confirm")
    )

    async def _save_log_async(*a: Any, **k: Any) -> None:
        rec["strategy_calls"].append("log")

    monkeypatch.setattr(async_mod, "save_log", _save_log_async)

    # celery Task 在 `.run()` 直调时 request.id 为 None；push_request 才能钉住固定 id
    task = mod.task_parse_document.run.__self__
    task.push_request(id=TASK_ID)
    try:
        yield rec
    finally:
        task.pop_request()


async def _record_strategy(rec: dict[str, Any], kind: str) -> None:
    rec["strategy_calls"].append(kind)


async def _async_value(value: Any) -> Any:
    return value


async def _record_upload(rec: dict[str, Any], key: str, ctype: str) -> None:
    rec["uploaded"].append({"key": key, "content_type": ctype})


async def _record_nodes(rec: dict[str, Any], doc_id: str, task_id: str, nodes: list[Any]) -> None:
    rec["saved_nodes"].append({"doc_id": doc_id, "task_id": task_id, "count": len(nodes)})


def _fake_parser(monkeypatch: pytest.MonkeyPatch, result: Any) -> list[str]:
    """替换 DocumentParser，返回被解析的路径列表"""
    parsed: list[str] = []

    class _Parser:
        async def parse(self, path: str) -> Any:
            parsed.append(path)
            if isinstance(result, Exception):
                raise result
            return result

    import app.document.parser as parser_mod

    monkeypatch.setattr(parser_mod, "DocumentParser", _Parser)
    return parsed


class TestHappyPathLocalFile:
    def test_parses_local_file_and_uploads_text(self, harness, monkeypatch, tmp_path):
        local = tmp_path / "a.md"
        local.write_text("# 标题", encoding="utf-8")
        _fake_parser(monkeypatch, _ParseResult(text="正文内容", nodes=["n1", "n2"]))

        out = mod.task_parse_document.run(DOC_ID, str(local))

        assert out == {"doc_id": DOC_ID, "text": "正文内容", "metadata": {"k": "v"}, "file_type": 1}
        assert harness["uploaded"] == [{"key": EXPECTED_TEXT_KEY, "content_type": "text/plain"}]
        assert harness["saved_nodes"] == [{"doc_id": DOC_ID, "task_id": TASK_ID, "count": 2}]
        assert harness["status"] == [DocumentTaskStatusEnum.SUCCESS.value]
        assert harness["pipeline"] == [DocumentPipelineStageEnum.PARSED.value]
        assert harness["failed"] == []

    def test_writes_document_row_with_structure_count(self, harness, monkeypatch, tmp_path):
        local = tmp_path / "a.md"
        local.write_text("x", encoding="utf-8")
        _fake_parser(monkeypatch, _ParseResult(nodes=["n1"]))

        mod.task_parse_document.run(DOC_ID, str(local))

        executed = harness["sessions"][0].executed
        # UPDATE document 是第一次会话唯一的下发语句
        assert len(executed) == 1
        assert "structure_node_count" in str(executed[0])


class TestHappyPathRemoteFile:
    def test_downloads_when_path_is_not_local(self, harness, monkeypatch, tmp_path):
        _fake_parser(monkeypatch, _ParseResult())
        out = mod.task_parse_document.run(DOC_ID, "s3-bucket/missing.pdf")
        assert out["doc_id"] == DOC_ID
        assert harness["uploaded"][0]["key"] == EXPECTED_TEXT_KEY

    def test_temp_file_is_removed_after_parse(self, harness, monkeypatch):
        """MinIO 下载后落盘的临时文件必须删掉，否则 worker 长期跑会堆 /tmp"""
        import glob
        import tempfile

        _fake_parser(monkeypatch, _ParseResult())
        before = set(glob.glob(f"{tempfile.gettempdir()}/*.pdf"))
        mod.task_parse_document.run(DOC_ID, "s3-bucket/missing.pdf")
        assert set(glob.glob(f"{tempfile.gettempdir()}/*.pdf")) == before


class TestEmptyTextFails:
    def test_empty_text_marks_task_failed(self, harness, monkeypatch, tmp_path):
        local = tmp_path / "a.md"
        local.write_text("x", encoding="utf-8")
        _fake_parser(monkeypatch, _ParseResult(text="   "))

        out = mod.task_parse_document.run(DOC_ID, str(local))

        assert out == {"doc_id": DOC_ID}  # 失败分支只回 doc_id，不带 text
        assert len(harness["failed"]) == 1
        assert "解析内容为空" in harness["failed"][0]["error"]
        assert harness["status"] == []
        assert harness["uploaded"] == []

    def test_none_text_marks_task_failed(self, harness, monkeypatch, tmp_path):
        local = tmp_path / "a.md"
        local.write_text("x", encoding="utf-8")
        _fake_parser(monkeypatch, _ParseResult(text=None))

        out = mod.task_parse_document.run(DOC_ID, str(local))
        assert out == {"doc_id": DOC_ID}
        assert harness["failed"]


class TestParseError:
    def test_parser_exception_is_swallowed_and_reported(self, harness, monkeypatch, tmp_path):
        local = tmp_path / "a.md"
        local.write_text("x", encoding="utf-8")
        _fake_parser(monkeypatch, RuntimeError("boom"))

        out = mod.task_parse_document.run(DOC_ID, str(local))

        assert out == {"doc_id": DOC_ID}
        assert harness["failed"][0]["error"] == "boom"
        assert harness["failed"][0]["stage"] == mod.DocumentTaskStageEnum.CONTENT_PARSE.value
        assert harness["status"] == []
        assert harness["pipeline"] == []

    def test_does_not_recommend_strategy_on_failure(self, harness, monkeypatch, tmp_path):
        local = tmp_path / "a.md"
        local.write_text("x", encoding="utf-8")
        _fake_parser(monkeypatch, RuntimeError("boom"))

        mod.task_parse_document.run(DOC_ID, str(local))
        assert harness["strategy_calls"] == []


class TestStrategyRecommendation:
    def test_runs_after_successful_parse(self, harness, monkeypatch, tmp_path):
        local = tmp_path / "a.md"
        local.write_text("x", encoding="utf-8")
        _fake_parser(monkeypatch, _ParseResult())
        mod.task_parse_document.run(DOC_ID, str(local))
        # recommend → (无 plan 则不 confirm) → 写业务日志
        assert harness["strategy_calls"] == ["recommend", "log"]

    def test_failure_is_swallowed(self, harness, monkeypatch, tmp_path):
        """策略推荐失败不能影响解析结果——历史上曾是主流程的一部分"""
        local = tmp_path / "a.md"
        local.write_text("x", encoding="utf-8")
        _fake_parser(monkeypatch, _ParseResult())

        import app.document.services.document_strategy_service as strategy_mod

        def _boom(*a, **k):
            raise RuntimeError("recommend failed")

        monkeypatch.setattr(strategy_mod, "recommend_strategy", _boom)
        out = mod.task_parse_document.run(DOC_ID, str(local))
        assert out["text"] == "正文内容"
        assert harness["failed"] == []


class TestLogs:
    def test_logs_start_and_complete(self, harness, monkeypatch, tmp_path):
        local = tmp_path / "a.md"
        local.write_text("x", encoding="utf-8")
        _fake_parser(monkeypatch, _ParseResult(nodes=["n1"]))
        mod.task_parse_document.run(DOC_ID, str(local))

        messages = [entry["message"] for entry in harness["logs"]]
        assert "开始解析文档内容。" in messages
        assert "文档解析完成。" in messages
        complete = next(e for e in harness["logs"] if e["message"] == "文档解析完成。")
        assert complete["detail"]["structure_node_count"] == 1
