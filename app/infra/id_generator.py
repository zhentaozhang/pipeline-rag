"""Snowflake ID 生成器：64 bit = 1(符号) + 41(时间戳ms) + 5(数据中心) + 5(机器ID) + 12(序列号)。

worker_id 由文件锁段位分配保证部署内不重复，崩溃即回收；细节与实测见
docs/engineering-notes.md「app/infra/id_generator.py」。
"""

from __future__ import annotations

import hashlib
import os
import socket
import tempfile
import threading
import time
from contextlib import suppress

import structlog

logger = structlog.get_logger(__name__)

_DEFAULT_SLOT_DIR = os.path.join(tempfile.gettempdir(), "pipeline-rag-snowflake")

# 可分配的 worker 槽位上限（= MAX_WORKER_ID），供测试与文档引用
MAX_SLOT = 31


class SnowflakeIDGenerator:
    """
    线程安全的 Snowflake ID 生成器。
    Bit 布局见模块 docstring。
    """

    EPOCH = 1288834974657
    WORKER_ID_BITS = 5
    DATACENTER_ID_BITS = 5
    SEQUENCE_BITS = 12
    MAX_WORKER_ID = (1 << WORKER_ID_BITS) - 1
    MAX_DATACENTER_ID = (1 << DATACENTER_ID_BITS) - 1
    MAX_SEQUENCE = (1 << SEQUENCE_BITS) - 1
    TIMESTAMP_SHIFT = WORKER_ID_BITS + DATACENTER_ID_BITS + SEQUENCE_BITS
    DATACENTER_ID_SHIFT = WORKER_ID_BITS + SEQUENCE_BITS
    WORKER_ID_SHIFT = SEQUENCE_BITS

    def __init__(self, worker_id: int = 1, datacenter_id: int = 0) -> None:
        if not (0 <= worker_id <= self.MAX_WORKER_ID):
            raise ValueError(f"worker_id must be 0~{self.MAX_WORKER_ID}, got {worker_id}")
        if not (0 <= datacenter_id <= self.MAX_DATACENTER_ID):
            raise ValueError(
                f"datacenter_id must be 0~{self.MAX_DATACENTER_ID}, got {datacenter_id}"
            )
        self.worker_id = worker_id
        self.datacenter_id = datacenter_id
        self._sequence = 0
        self._last_timestamp = -1
        self._lock = threading.Lock()

    def next_id(self) -> int:
        with self._lock:
            ts = self._current_ms()
            if ts < self._last_timestamp:
                raise RuntimeError("Clock moved backwards. Refusing to generate ID.")
            if ts == self._last_timestamp:
                self._sequence = (self._sequence + 1) & self.MAX_SEQUENCE
                if self._sequence == 0:
                    ts = self._wait_next_ms(self._last_timestamp)
            else:
                self._sequence = 0
            self._last_timestamp = ts
            return (
                ((ts - self.EPOCH) << self.TIMESTAMP_SHIFT)
                | (self.datacenter_id << self.DATACENTER_ID_SHIFT)
                | (self.worker_id << self.WORKER_ID_SHIFT)
                | self._sequence
            )

    def _current_ms(self) -> int:
        return int(time.time() * 1000)

    def _wait_next_ms(self, last: int) -> int:
        ts = self._current_ms()
        while ts <= last:
            ts = self._current_ms()
        return ts


# 持有槽位锁的文件描述符：必须活到进程退出，否则锁会被释放、槽位被其他进程抢走
_held_slot_fd: int | None = None
_held_slot_index: int | None = None


def _try_flock(fd: int) -> bool:
    """非阻塞取排他锁。Windows 无 fcntl：直接视为成功（退化为 pid 派生）。"""
    try:
        import fcntl
    except ImportError:  # pragma: no cover - Windows
        return True
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def acquire_worker_slot() -> int:
    """用文件锁抢占一个 0~31 的 worker 槽位，返回槽位号。

    同一 `SNOWFLAKE_SLOT_DIR` 下的每个进程拿到互不相同的槽位；崩溃时内核
    释放锁，槽位自动回收。所有槽位都被占用（>32 个进程）时退化为 pid 派生
    并告警——此时应显式设置 `SNOWFLAKE_WORKER_ID` 或拆分部署。
    """
    global _held_slot_fd, _held_slot_index
    if _held_slot_index is not None:
        return _held_slot_index

    slot_dir = os.getenv("SNOWFLAKE_SLOT_DIR", "").strip() or _DEFAULT_SLOT_DIR
    try:
        os.makedirs(slot_dir, exist_ok=True)
    except OSError:
        logger.warning("snowflake slot dir not writable, falling back to pid", dir=slot_dir)
        _held_slot_index = os.getpid() % (SnowflakeIDGenerator.MAX_WORKER_ID + 1)
        return _held_slot_index

    for slot in range(SnowflakeIDGenerator.MAX_WORKER_ID + 1):
        path = os.path.join(slot_dir, f"slot-{slot}.lock")
        try:
            fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        except OSError:
            continue
        if _try_flock(fd):
            _held_slot_fd = fd
            _held_slot_index = slot
            return slot
        os.close(fd)

    logger.warning(
        "all snowflake worker slots busy, falling back to pid-derived worker id",
        slots=SnowflakeIDGenerator.MAX_WORKER_ID + 1,
        hint="进程数超过 32 时请显式设置 SNOWFLAKE_WORKER_ID 或拆分部署",
    )
    _held_slot_index = os.getpid() % (SnowflakeIDGenerator.MAX_WORKER_ID + 1)
    return _held_slot_index


def _datacenter_id() -> int:
    digest = hashlib.sha256(socket.gethostname().encode()).digest()
    return int.from_bytes(digest[:2], "big") % (SnowflakeIDGenerator.MAX_DATACENTER_ID + 1)


def resolve_ids() -> tuple[int, int]:
    """解析本进程的 (worker_id, datacenter_id)。

    `SNOWFLAKE_WORKER_ID` 显式设置时直接采用（部署方负责唯一性）；
    否则走文件锁槽位分配。
    """
    raw = os.getenv("SNOWFLAKE_WORKER_ID", "").strip()
    if raw:
        try:
            value = int(raw)
        except ValueError as exc:
            raise ValueError(f"SNOWFLAKE_WORKER_ID must be an integer, got {raw!r}") from exc
        if not (0 <= value <= SnowflakeIDGenerator.MAX_WORKER_ID):
            raise ValueError(
                f"SNOWFLAKE_WORKER_ID must be 0~{SnowflakeIDGenerator.MAX_WORKER_ID}, got {value}"
            )
        return value, _datacenter_id()
    return acquire_worker_slot(), _datacenter_id()


_generator_lock = threading.Lock()
_default_generator: SnowflakeIDGenerator | None = None


def reset_id_generator() -> None:
    """丢弃当前生成器（测试用）。不释放槽位锁，避免同进程重复分配。"""
    global _default_generator
    with _generator_lock:
        _default_generator = None


def get_id_generator() -> SnowflakeIDGenerator:
    global _default_generator
    if _default_generator is None:
        with _generator_lock:
            if _default_generator is None:
                worker_id, datacenter_id = resolve_ids()
                _default_generator = SnowflakeIDGenerator(
                    worker_id=worker_id, datacenter_id=datacenter_id
                )
                logger.debug(
                    "snowflake generator ready", worker_id=worker_id, datacenter_id=datacenter_id
                )
    return _default_generator


def next_id() -> int:
    return get_id_generator().next_id()


def next_id_int() -> int:
    return next_id()


def next_id_str() -> str:
    return str(next_id())


def release_worker_slot() -> None:
    """显式释放槽位锁（仅测试/进程退出前需要，正常依赖 fd 随进程关闭）"""
    global _held_slot_fd, _held_slot_index
    if _held_slot_fd is not None:
        with suppress(OSError):
            os.close(_held_slot_fd)
    _held_slot_fd = None
    _held_slot_index = None
