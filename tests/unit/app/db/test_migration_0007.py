"""0007_fact_bitemporal 的方言守卫测试。

user_fact_memory 是 pgvector 表，DDL 全是 PG 方言；而 alembic/env.py 的 URL 恒为
MySQL。没有守卫时整条迁移链在 MySQL 上以 1064 失败（CI migration / integration 红）。
这里验证：非 PG 方言下 upgrade/downgrade 都是空操作，PG 方言下才会执行 DDL。
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

_PATH = Path(__file__).resolve().parents[4] / "alembic" / "versions" / "0007_fact_bitemporal.py"


def _load(monkeypatch, dialect_name: str):
    """按文件路径加载迁移模块（迁移文件名不是合法标识符，不能 import_module）。"""
    spec = importlib.util.spec_from_file_location("migration_0007_under_test", _PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    executed: list[str] = []

    class _Bind:
        def execute(self, stmt):
            executed.append(str(stmt))

    context = SimpleNamespace(dialect=SimpleNamespace(name=dialect_name))
    monkeypatch.setattr(mod.op, "get_context", lambda: context)
    monkeypatch.setattr(mod.op, "get_bind", lambda: _Bind())
    return mod, executed


def test_guard_detects_postgresql(monkeypatch):
    mod, _ = _load(monkeypatch, "postgresql")
    assert mod._is_postgresql() is True


@pytest.mark.parametrize("dialect", ["mysql", "sqlite"])
def test_upgrade_skips_non_postgresql(monkeypatch, dialect):
    mod, executed = _load(monkeypatch, dialect)
    mod.upgrade()
    assert executed == []


@pytest.mark.parametrize("dialect", ["mysql", "sqlite"])
def test_downgrade_skips_non_postgresql(monkeypatch, dialect):
    mod, executed = _load(monkeypatch, dialect)
    mod.downgrade()
    assert executed == []


def test_upgrade_runs_on_postgresql(monkeypatch):
    mod, executed = _load(monkeypatch, "postgresql")
    mod.upgrade()
    joined = " | ".join(executed)
    assert "CREATE EXTENSION IF NOT EXISTS vector" in joined
    assert "user_fact_memory" in joined
    assert "valid_at" in joined


def test_vector_column_stays_untyped():
    """事实表不建 HNSW、行数很小，裸 VECTOR 让换 embedding 模型不必改 DDL。"""
    src = _PATH.read_text(encoding="utf-8")
    assert "embedding vector NOT NULL" in src
