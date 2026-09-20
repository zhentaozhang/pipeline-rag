"""app/common/timeutil.py 的语义测试。

三个函数看起来都是"now"，但落点不同，混用会让 DB 比较差 8 小时。这里把差异
钉死，避免以后有人图省事改回 `datetime.now()`。
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from app.common.timeutil import (
    start_of_local_day_utc_naive,
    today_local,
    utc_now,
    utc_now_local,
    utc_now_naive,
)


class TestUtcNow:
    def test_is_aware_utc(self):
        now = utc_now()
        assert now.tzinfo is not None
        assert now.utcoffset() == timedelta(0)

    def test_close_to_system_clock(self):
        assert abs((utc_now() - datetime.now(UTC)).total_seconds()) < 5


class TestUtcNowNaive:
    def test_is_naive(self):
        assert utc_now_naive().tzinfo is None

    def test_matches_aware_utc_wall_clock(self):
        # 数值与 aware UTC 的墙钟一致（只是去掉 tzinfo），
        # 这样才能和 MySQL func.now() 在 TZ=UTC 容器下写入的值直接比较。
        naive = utc_now_naive()
        aware = utc_now()
        assert abs((aware.replace(tzinfo=None) - naive).total_seconds()) < 5


class TestUtcNowLocal:
    def test_is_aware(self):
        assert utc_now_local().tzinfo is not None

    def test_same_instant_as_utc(self):
        local = utc_now_local()
        assert abs((local - utc_now()).total_seconds()) < 5


class TestTodayLocal:
    def test_returns_date(self):
        assert isinstance(today_local(), date)

    def test_matches_local_now(self):
        assert today_local() == datetime.now(UTC).astimezone().date()


class TestStartOfLocalDay:
    def test_is_naive_and_not_after_now(self):
        midnight = start_of_local_day_utc_naive()
        assert midnight.tzinfo is None
        assert midnight <= utc_now_naive()

    def test_within_last_25_hours(self):
        midnight = start_of_local_day_utc_naive()
        delta = utc_now_naive() - midnight
        assert timedelta(0) <= delta < timedelta(hours=25)

    def test_corresponds_to_local_midnight(self):
        # 把 naive UTC 还原成 aware UTC，再转本地时区，应该是本地 00:00。
        as_local = start_of_local_day_utc_naive().replace(tzinfo=UTC).astimezone()
        assert (as_local.hour, as_local.minute, as_local.second, as_local.microsecond) == (
            0,
            0,
            0,
            0,
        )
        assert as_local.date() == today_local()

    def test_differs_from_naive_utc_midnight_unless_utc(self):
        """在非 UTC 时区，"本地零点换算成 UTC" 与 "UTC 零点" 不是同一个时刻。

        这正是修复前的 bug：`datetime.now().replace(hour=0)` 在 UTC+8 下拿到的是
        本地零点，却被当成 UTC 零点去和 DB 里的 UTC 值比，导致跨零点统计偏 8 小时。
        """
        utc_midnight = utc_now_naive().replace(hour=0, minute=0, second=0, microsecond=0)
        local_offset = datetime.now(UTC).astimezone().utcoffset() or timedelta(0)
        if local_offset == timedelta(0):
            assert start_of_local_day_utc_naive() == utc_midnight
        else:
            assert start_of_local_day_utc_naive() != utc_midnight
