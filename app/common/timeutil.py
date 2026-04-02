"""统一时间取值入口。

落库/读库比较用 utc_now_naive，进程内计时用 utc_now，面向用户的今天用 today_local。
三种写法的历史问题见 docs/engineering-notes.md「app/common/timeutil.py」。
"""

from __future__ import annotations

from datetime import UTC, date, datetime

__all__ = [
    "start_of_local_day_utc_naive",
    "today_local",
    "utc_now",
    "utc_now_local",
    "utc_now_naive",
]


def utc_now() -> datetime:
    """当前时间（aware UTC）。用于进程内计时、事件时间戳、Span。"""
    return datetime.now(UTC)


def utc_now_naive() -> datetime:
    """当前时间（naive UTC）。用于写入/比较 MySQL ``DateTime`` 列。

    注意 ``replace(tzinfo=None)`` 不是"取本地时间"：数值仍是 UTC 的墙钟时间，
    只是去掉 tzinfo，以便和数据库里 ``func.now()`` 写入的无时区值直接比较。
    """
    return datetime.now(UTC).replace(tzinfo=None)


def utc_now_local() -> datetime:
    """当前时间（aware，本地时区）。用于需要本地时区的格式化输出。"""
    return datetime.now(UTC).astimezone()


def today_local() -> date:
    """本机时区的"今天"。用于日期锚定与面向用户的日期展示。"""
    return datetime.now(UTC).astimezone().date()


def start_of_local_day_utc_naive() -> datetime:
    """本机时区"今天零点"对应的 naive UTC 时间。

    典型用途：``WHERE created_at >= :today_start`` 统计"今日新增"，而
    ``created_at`` 是 MySQL 里 naive UTC 值。直接 ``datetime.now().replace(hour=0)``
    会拿本机零点当 UTC 零点用：在 UTC+8 下会把"今天 00:00~08:00"的 8 小时记录
    漏掉（或反过来多算）。这里先把本机零点还原成 UTC 再落回 naive。
    """
    local_now = datetime.now(UTC).astimezone()
    local_midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    return local_midnight.astimezone(UTC).replace(tzinfo=None)
