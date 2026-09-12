"""记忆治理 API（查看 / 编辑 / 清除）的单元测试"""

import json
from datetime import datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import Delete

from app.api.chat_memory import delete_memory, get_memory_snapshot, update_memory
from app.api.schemas.chat_memory import MemoryUpdateRequest
from app.api.schemas.chat_session import SessionIdRequest
from app.chat.history import ConversationSummaryPayload
from app.chat.memory_service import PersistentConversationMemoryService
from tests.fakes import FakeSession as _FakeDB


def _memory_row(
    *,
    summary_text: str = "旧摘要",
    summary_json: str | None = None,
    summary_version: int = 3,
    covered_exchange_id: int = 12,
    covered_exchange_count: int = 12,
    compression_count: int = 2,
) -> SimpleNamespace:
    if summary_json is None:
        summary_json = ConversationSummaryPayload(
            summary=summary_text, conversation_goal="把索引调优做完"
        ).model_dump_json(by_alias=True, exclude_none=True)
    return SimpleNamespace(
        summary_text=summary_text,
        summary_json=summary_json,
        summary_version=summary_version,
        covered_exchange_id=covered_exchange_id,
        covered_exchange_count=covered_exchange_count,
        compression_count=compression_count,
        updated_at=datetime(2026, 1, 2, 3, 4, 5),
    )


class TestMemorySnapshot:
    @pytest.mark.asyncio
    async def test_returns_summary_payload_and_cursor(self):
        db = _FakeDB(row=_memory_row())
        snapshot = await PersistentConversationMemoryService(db).get_snapshot("c1")

        assert snapshot is not None
        assert snapshot["summary"] == "旧摘要"
        assert snapshot["payload"] is not None
        assert snapshot["payload"]["conversationGoal"] == "把索引调优做完"
        assert snapshot["coveredExchangeId"] == 12
        assert snapshot["summaryVersion"] == 3
        assert snapshot["updatedAt"] == "2026-01-02T03:04:05"

    @pytest.mark.asyncio
    async def test_returns_none_without_memory(self):
        db = _FakeDB(row=None)
        assert await PersistentConversationMemoryService(db).get_snapshot("c1") is None

    @pytest.mark.asyncio
    async def test_payload_is_none_when_json_unparsable(self):
        db = _FakeDB(row=_memory_row(summary_json="{not json"))
        snapshot = await PersistentConversationMemoryService(db).get_snapshot("c1")

        assert snapshot is not None
        assert snapshot["payload"] is None
        assert snapshot["summary"] == "旧摘要"


class TestMemoryUpdate:
    @pytest.mark.asyncio
    async def test_bumps_version_and_syncs_summary_json(self):
        row = _memory_row(
            summary_json=json.dumps(
                {"summary": "旧摘要", "conversationGoal": "把索引调优做完"}, ensure_ascii=False
            )
        )
        db = _FakeDB(row=row)

        snapshot = await PersistentConversationMemoryService(db).update_summary_text(
            "c1", "人工改写后的摘要"
        )

        assert db.commits == 1
        assert row.summary_text == "人工改写后的摘要"
        stored = json.loads(row.summary_json)
        assert stored["summary"] == "人工改写后的摘要"
        assert stored["conversationGoal"] == "把索引调优做完"
        # bump 版本让并发压缩走 CAS 重试，而不是静默覆盖人工编辑
        assert row.summary_version == 4
        assert snapshot is not None
        assert snapshot["summary"] == "人工改写后的摘要"

    @pytest.mark.asyncio
    async def test_returns_none_without_memory(self):
        db = _FakeDB(row=None)
        assert (
            await PersistentConversationMemoryService(db).update_summary_text("c1", "新摘要")
            is None
        )
        assert db.commits == 0

    @pytest.mark.asyncio
    async def test_tolerates_broken_summary_json(self):
        row = _memory_row(summary_json="not-json-at-all")
        db = _FakeDB(row=row)

        snapshot = await PersistentConversationMemoryService(db).update_summary_text("c1", "新摘要")

        assert snapshot is not None
        assert json.loads(row.summary_json) == {"summary": "新摘要"}


class TestMemoryDelete:
    @pytest.mark.asyncio
    async def test_deletes_summary_and_facts(self, monkeypatch):
        deleted: list[str] = []

        class FakeStore:
            async def delete_by_conversation(self, conversation_id: str) -> int:
                deleted.append(conversation_id)
                return 4

        monkeypatch.setattr("app.memory.facts.FactMemoryStore", FakeStore)

        db = _FakeDB(rowcount=1)
        counts = await PersistentConversationMemoryService(db).delete_all("c1")

        assert counts == {"summary_deleted": 1, "facts_deleted": 4}
        assert db.commits == 1
        assert deleted == ["c1"]
        assert any(isinstance(stmt, Delete) for stmt in db.executed)

    @pytest.mark.asyncio
    async def test_fact_delete_failure_does_not_fail_summary_delete(self, monkeypatch):
        class BoomStore:
            async def delete_by_conversation(self, conversation_id: str) -> int:
                raise RuntimeError("pg down")

        monkeypatch.setattr("app.memory.facts.FactMemoryStore", BoomStore)

        db = _FakeDB(rowcount=1)
        counts = await PersistentConversationMemoryService(db).delete_all("c1")

        assert counts == {"summary_deleted": 1, "facts_deleted": 0}


class TestMemoryApi:
    @pytest.mark.asyncio
    async def test_snapshot_endpoint_reports_memory(self, monkeypatch):
        class FakeService:
            def __init__(self, db):
                self.db = db

            async def get_snapshot(self, conversation_id: str):
                return {
                    "summary": "摘要内容",
                    "payload": None,
                    "coveredExchangeId": 5,
                    "coveredExchangeCount": 5,
                    "compressionCount": 1,
                    "summaryVersion": 2,
                    "updatedAt": None,
                }

        monkeypatch.setattr(
            "app.chat.memory_service.PersistentConversationMemoryService", FakeService
        )

        resp = await get_memory_snapshot(SessionIdRequest(conversationId="c1"), db=None)

        assert resp["code"] == 0
        assert resp["data"]["conversationId"] == "c1"
        assert resp["data"]["hasMemory"] is True
        assert resp["data"]["summary"] == "摘要内容"
        assert resp["data"]["summaryVersion"] == 2

    @pytest.mark.asyncio
    async def test_snapshot_endpoint_without_memory(self, monkeypatch):
        class FakeService:
            def __init__(self, db):
                self.db = db

            async def get_snapshot(self, conversation_id: str):
                return None

        monkeypatch.setattr(
            "app.chat.memory_service.PersistentConversationMemoryService", FakeService
        )

        resp = await get_memory_snapshot(SessionIdRequest(conversationId="c1"), db=None)

        assert resp["code"] == 0
        assert resp["data"]["hasMemory"] is False
        assert resp["data"]["summary"] == ""

    @pytest.mark.asyncio
    async def test_update_endpoint_rejects_blank_summary(self):
        resp = await update_memory(MemoryUpdateRequest(conversationId="c1", summary="   "), db=None)

        assert resp["code"] == -100
        assert "不能为空" in resp["message"]

    @pytest.mark.asyncio
    async def test_update_endpoint_fails_without_memory(self, monkeypatch):
        class FakeService:
            def __init__(self, db):
                self.db = db

            async def update_summary_text(self, conversation_id: str, text: str):
                return None

        monkeypatch.setattr(
            "app.chat.memory_service.PersistentConversationMemoryService", FakeService
        )

        resp = await update_memory(
            MemoryUpdateRequest(conversationId="c1", summary="新摘要"), db=None
        )

        assert resp["code"] == -100
        assert "尚无摘要记忆" in resp["message"]

    @pytest.mark.asyncio
    async def test_update_endpoint_returns_snapshot(self, monkeypatch):
        captured: list[tuple[str, str]] = []

        class FakeService:
            def __init__(self, db):
                self.db = db

            async def update_summary_text(self, conversation_id: str, text: str):
                captured.append((conversation_id, text))
                return {
                    "summary": text,
                    "payload": None,
                    "coveredExchangeId": 5,
                    "coveredExchangeCount": 5,
                    "compressionCount": 1,
                    "summaryVersion": 3,
                    "updatedAt": None,
                }

        monkeypatch.setattr(
            "app.chat.memory_service.PersistentConversationMemoryService", FakeService
        )

        resp = await update_memory(
            MemoryUpdateRequest(conversationId="c1", summary="  新摘要  "), db=None
        )

        assert resp["code"] == 0
        assert captured == [("c1", "新摘要")]
        assert resp["data"]["hasMemory"] is True

    @pytest.mark.asyncio
    async def test_delete_endpoint_returns_counts(self, monkeypatch):
        class FakeService:
            def __init__(self, db):
                self.db = db

            async def delete_all(self, conversation_id: str):
                return {"summary_deleted": 1, "facts_deleted": 2}

        monkeypatch.setattr(
            "app.chat.memory_service.PersistentConversationMemoryService", FakeService
        )

        resp = await delete_memory(SessionIdRequest(conversationId="c1"), db=None)

        assert resp["code"] == 0
        assert resp["data"] == {
            "conversationId": "c1",
            "summaryDeleted": 1,
            "factsDeleted": 2,
        }
