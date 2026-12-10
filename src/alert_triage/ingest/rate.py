"""接入速率（根目录第 15 条）：最近 60 秒内每秒平均接收多少条告警。

在内存里记最近 60 秒每个请求接收的条数（Colin 的决定），时间取自注入的 Clock。
"接收"与守恒等式里的"接收数"一致：一个请求里解析出的全部告警，含被拒绝和重复投递的。
服务刚启动不满 60 秒时，仍按 60 秒平均（偏低），换来一个口径固定、好解释的数。
"""

from collections import deque
from datetime import datetime, timedelta

from alert_triage.clock import Clock

WINDOW = timedelta(seconds=60)


class IngestRate:
    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self._requests: deque[tuple[datetime, int]] = deque()  # (收到的时间, 条数)，按时间先后
        self._total = 0  # 窗口内的条数之和，避免每次都重新求和

    def record(self, count: int) -> None:
        now = self._clock.now()
        self._requests.append((now, count))
        self._total += count
        self._expire(now)

    def per_second(self) -> float:
        self._expire(self._clock.now())
        return self._total / WINDOW.total_seconds()

    def _expire(self, now: datetime) -> None:
        """丢掉窗口外的请求：恰好 60 秒前收到的已不在窗口内。"""
        while self._requests and now - self._requests[0][0] >= WINDOW:
            _, count = self._requests.popleft()
            self._total -= count
