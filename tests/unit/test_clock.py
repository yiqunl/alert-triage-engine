"""clock 模块的单元测试。"""

from datetime import datetime, timedelta, timezone

import pytest

from alert_triage import clock as clock_module
from alert_triage.clock import FakeClock, SystemClock

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


# ---------- FakeClock ----------

def test_fake_clock_starts_at_given_time():
    assert FakeClock(T0).now() == T0


def test_fake_clock_does_not_move_on_its_own():
    clock = FakeClock(T0)
    clock.now()
    assert clock.now() == T0


def test_advance_moves_forward_by_seconds():
    clock = FakeClock(T0)
    clock.advance(60)
    assert clock.now() == T0 + timedelta(seconds=60)


def test_advance_accumulates():
    clock = FakeClock(T0)
    clock.advance(30)
    clock.advance(6 * 3600)
    assert clock.now() == T0 + timedelta(seconds=30 + 6 * 3600)


def test_advance_accepts_fractional_seconds():
    clock = FakeClock(T0)
    clock.advance(0.5)
    assert clock.now() == T0 + timedelta(milliseconds=500)


def test_advance_zero_keeps_time():
    clock = FakeClock(T0)
    clock.advance(0)
    assert clock.now() == T0


def test_advance_negative_is_rejected():
    clock = FakeClock(T0)
    with pytest.raises(ValueError):
        clock.advance(-1)
    assert clock.now() == T0  # 失败的推进不改变时间


def test_fake_clock_rejects_naive_datetime():
    with pytest.raises(ValueError):
        FakeClock(datetime(2026, 1, 1))


def test_fake_clock_rejects_non_utc_offset():
    beijing = timezone(timedelta(hours=8))
    with pytest.raises(ValueError):
        FakeClock(datetime(2026, 1, 1, tzinfo=beijing))


# ---------- SystemClock ----------

def test_system_clock_returns_utc():
    assert SystemClock().now().utcoffset() == timedelta(0)


def _fake_system_time(monkeypatch, readings):
    """让 SystemClock 依次读到给定的系统时间，用来模拟 NTP 往回校时。"""
    values = iter(readings)

    class _FakeDatetime:
        @staticmethod
        def now(tz):
            return next(values)

    monkeypatch.setattr(clock_module, "datetime", _FakeDatetime)


def test_system_clock_follows_system_time_forward(monkeypatch):
    _fake_system_time(monkeypatch, [T0, T0 + timedelta(seconds=5)])
    clock = SystemClock()
    assert clock.now() == T0
    assert clock.now() == T0 + timedelta(seconds=5)


def test_system_clock_never_goes_backwards(monkeypatch):
    # 系统时间：T0 -> 往回拨 3 秒 -> 恢复到 T0+1
    _fake_system_time(
        monkeypatch,
        [T0, T0 - timedelta(seconds=3), T0 + timedelta(seconds=1)],
    )
    clock = SystemClock()
    assert clock.now() == T0
    assert clock.now() == T0  # 系统时间倒退时停在上一次的值
    assert clock.now() == T0 + timedelta(seconds=1)  # 系统时间追上来后继续前进
