"""Snowflake ID 生成器测试。

核心回归：`uvicorn --workers 4` + `celery-worker -c 4` + `celery-beat` 共 9 个进程
过去全部拿 (worker_id=0, datacenter_id=0)，同毫秒撞号直接导致主键写入失败。
这里验证文件锁槽位分配能让并发进程拿到互不相同的 worker_id。
"""

from __future__ import annotations

import multiprocessing
import os
import threading

import pytest

from app.infra.id_generator import (
    MAX_SLOT,
    SnowflakeIDGenerator,
    _datacenter_id,
    acquire_worker_slot,
    get_id_generator,
    next_id,
    next_id_int,
    next_id_str,
    release_worker_slot,
    reset_id_generator,
    resolve_ids,
)


@pytest.fixture(autouse=True)
def _clean() -> None:
    yield
    reset_id_generator()


class TestGeneratorBasics:
    def test_ids_are_monotonic(self):
        gen = SnowflakeIDGenerator(worker_id=1, datacenter_id=0)
        ids = [gen.next_id() for _ in range(1000)]
        assert ids == sorted(ids)
        assert len(set(ids)) == 1000

    def test_sequence_overflow_waits_next_ms(self):
        gen = SnowflakeIDGenerator(worker_id=1, datacenter_id=0)
        gen._current_ms = lambda: 1_000_000  # 冻住时钟
        base = gen.next_id()
        # 同一毫秒内生成 4096 个后必须等到下一毫秒
        for _ in range(SnowflakeIDGenerator.MAX_SEQUENCE):
            gen.next_id()
        gen._current_ms = lambda: 1_000_001
        nxt = gen.next_id()
        assert nxt > base

    def test_worker_id_bounds(self):
        with pytest.raises(ValueError, match="worker_id must be"):
            SnowflakeIDGenerator(worker_id=32)
        with pytest.raises(ValueError, match="worker_id must be"):
            SnowflakeIDGenerator(worker_id=-1)

    def test_datacenter_id_bounds(self):
        with pytest.raises(ValueError, match="datacenter_id must be"):
            SnowflakeIDGenerator(datacenter_id=32)

    def test_clock_backwards_raises(self):
        gen = SnowflakeIDGenerator(worker_id=1, datacenter_id=0)
        gen._current_ms = lambda: 2_000_000
        gen.next_id()
        gen._current_ms = lambda: 1_999_000
        with pytest.raises(RuntimeError, match="Clock moved backwards"):
            gen.next_id()

    def test_bit_layout(self):
        gen = SnowflakeIDGenerator(worker_id=5, datacenter_id=3)
        gen._current_ms = lambda: gen.EPOCH + 12345
        value = gen.next_id()
        assert value & gen.MAX_SEQUENCE == 0  # 首条序列号 0
        assert (value >> gen.WORKER_ID_SHIFT) & gen.MAX_WORKER_ID == 5
        assert (value >> gen.DATACENTER_ID_SHIFT) & gen.MAX_DATACENTER_ID == 3
        assert (value >> gen.TIMESTAMP_SHIFT) + gen.EPOCH == gen.EPOCH + 12345


class TestSlotAllocation:
    def test_returns_valid_slot(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SNOWFLAKE_SLOT_DIR", str(tmp_path))
        monkeypatch.delenv("SNOWFLAKE_WORKER_ID", raising=False)
        release_worker_slot()
        slot = acquire_worker_slot()
        assert 0 <= slot <= MAX_SLOT

    def test_same_process_gets_same_slot(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SNOWFLAKE_SLOT_DIR", str(tmp_path))
        release_worker_slot()
        assert acquire_worker_slot() == acquire_worker_slot()

    def test_concurrent_processes_get_distinct_slots(self, tmp_path):
        """这是本次修复的核心断言：多进程必须拿到不同 worker_id。"""
        slots = _spawn_slot_workers(str(tmp_path), count=6)
        assert len(set(slots)) == len(slots), f"slot collision: {slots}"
        assert all(0 <= s <= MAX_SLOT for s in slots)

    def test_falls_back_when_dir_not_writable(self, monkeypatch):
        monkeypatch.setenv("SNOWFLAKE_SLOT_DIR", "/dev/null/not-a-dir")
        release_worker_slot()
        slot = acquire_worker_slot()
        assert 0 <= slot <= MAX_SLOT  # pid 派生，仍在合法范围

    def test_all_slots_busy_falls_back(self, tmp_path, monkeypatch):
        """32 个槽位全被占用时不能崩，只能退化并告警。"""
        # 用真实文件锁占满所有槽位
        import fcntl

        fds = []
        try:
            for slot in range(MAX_SLOT + 1):
                path = tmp_path / f"slot-{slot}.lock"
                fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fds.append(fd)

            monkeypatch.setenv("SNOWFLAKE_SLOT_DIR", str(tmp_path))
            release_worker_slot()
            slot = acquire_worker_slot()
            assert 0 <= slot <= MAX_SLOT
        finally:
            for fd in fds:
                os.close(fd)


class TestResolveIds:
    def test_explicit_worker_id_wins(self, monkeypatch):
        monkeypatch.setenv("SNOWFLAKE_WORKER_ID", "7")
        assert resolve_ids()[0] == 7

    def test_explicit_out_of_range_raises(self, monkeypatch):
        monkeypatch.setenv("SNOWFLAKE_WORKER_ID", "99")
        with pytest.raises(ValueError, match="SNOWFLAKE_WORKER_ID must be 0~"):
            resolve_ids()

    def test_non_integer_raises(self, monkeypatch):
        monkeypatch.setenv("SNOWFLAKE_WORKER_ID", "abc")
        with pytest.raises(ValueError, match="must be an integer"):
            resolve_ids()

    def test_datacenter_is_stable(self):
        assert _datacenter_id() == _datacenter_id()
        assert 0 <= _datacenter_id() <= SnowflakeIDGenerator.MAX_DATACENTER_ID


class TestModuleLevelApi:
    def test_next_id_helpers_agree(self):
        int_id = next_id_int()
        assert isinstance(int_id, int)
        assert next_id_str().isdigit()
        assert next_id() > 0

    def test_get_id_generator_is_singleton(self):
        assert get_id_generator() is get_id_generator()

    def test_reset_allows_new_generator(self):
        first = get_id_generator()
        reset_id_generator()
        assert get_id_generator() is not first

    def test_next_id_unique_across_threads(self):
        gen_holder: list[int] = []
        error: list[BaseException] = []

        def worker() -> None:
            try:
                for _ in range(500):
                    gen_holder.append(next_id())
            except BaseException as exc:  # pragma: no cover
                error.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not error
        assert len(set(gen_holder)) == len(gen_holder)


# ── multiprocessing helper ─────────────────────────────────────────────────


def _slot_worker(
    slot_dir: str, out: multiprocessing.Queue, hold: multiprocessing.Event
) -> None:  # pragma: no cover
    os.environ["SNOWFLAKE_SLOT_DIR"] = slot_dir
    os.environ.pop("SNOWFLAKE_WORKER_ID", None)
    out.put(acquire_worker_slot())
    # 必须一直持有槽位到父进程放行：抢到就退出的话 fd 随之关闭、flock 释放，
    # 后启动的 worker 会合法地复用同一个槽号 —— 断言到的"碰撞"是测试自己的
    # 竞态，不是分配逻辑的问题（真实现里 worker 生命周期内一直持有 fd）。
    hold.wait(timeout=30)


def _spawn_slot_workers(slot_dir: str, count: int) -> list[int]:  # pragma: no cover
    ctx = multiprocessing.get_context("spawn")
    out: multiprocessing.Queue = ctx.Queue()
    hold = ctx.Event()
    procs = [ctx.Process(target=_slot_worker, args=(slot_dir, out, hold)) for _ in range(count)]
    for p in procs:
        p.start()
    try:
        results = [out.get(timeout=30) for _ in procs]
    finally:
        hold.set()
        for p in procs:
            p.join(timeout=30)
    return results
