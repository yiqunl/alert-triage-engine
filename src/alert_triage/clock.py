"""可注入时钟。

所有依赖"现在几点"的代码都通过 Clock 取时间，不直接调用 datetime.now()。
生产用 SystemClock，测试用 FakeClock 并显式推进，场景测试因此可以毫秒级、确定性复现。

注意区分两种时间：
- 处理时间：引擎自己"现在几点"，由 Clock 提供，保证只增不减。
- 事件时间：告警自带的时间戳，来自各发送节点，允许乱序，由业务逻辑处理。

全系统只使用带时区的 UTC 时间。
"""

from datetime import datetime, timedelta, timezone
from typing import Protocol


class Clock(Protocol):
    """时钟接口：返回当前处理时间（带时区的 UTC）。"""

    def now(self) -> datetime: ...


class SystemClock:
    """生产用时钟：读取系统时间，并保证返回值只增不减。

    NTP 往回校时会让系统时间倒退；此时返回上一次的值，
    避免"静默了多久"之类的计算出现负数。
    """

    def __init__(self) -> None:
        self._last: datetime | None = None

    def now(self) -> datetime:
        current = datetime.now(timezone.utc)
        if self._last is not None and current < self._last:
            return self._last
        self._last = current
        return current


class FakeClock:
    """测试用时钟：时间静止，只有调用 advance 才往前走。"""

    def __init__(self, start: datetime) -> None:
        _require_utc(start)
        self._now = start

    def now(self) -> datetime:
        return self._now

    def advance(self, seconds: float) -> None:
        """把时间往前推进 seconds 秒；不允许倒退。"""
        if seconds < 0:
            raise ValueError(f"clock cannot move backwards: {seconds}s")
        self._now += timedelta(seconds=seconds)


def _require_utc(value: datetime) -> None:
    # 不带时区的时间无法和带时区的时间比较，且时区含义不明，直接拒绝。
    if value.utcoffset() != timedelta(0):
        raise ValueError(f"expected a timezone-aware UTC datetime, got {value!r}")
