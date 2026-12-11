"""进程内回放：按场景的时间线推进假时钟、把请求发给接入接口、驱动关联。

不依赖具体的 HTTP 客户端：传进来"怎么发请求"和"怎么跑一片关联"两个函数。
场景测试里它们是 TestClient.post 和 runner.step（在应用线程里调用），整条链路是真实的：
接入 -> 指纹 -> 关联 -> 事件，只有时间是假的，所以几个小时的场景毫秒级跑完、结果确定。
"""

from collections.abc import Callable
from datetime import datetime, timedelta

from alert_triage.clock import FakeClock
from alert_triage.generators.scenario import Scenario, Step, render_body

# 两个请求之间、以及最后一步之后，时钟每次推进的步长。每推进一次就把关联跑到没有积压（含 tick）。
# 静默期、hold、flapping 都是分钟级，30 秒的精度足够，又不至于让几小时的场景跑上千次。
SETTLE_EVERY = timedelta(seconds=30)


class Replayer:
    def __init__(
        self,
        post: Callable[[str, object], int],  # (路径, 请求体) -> HTTP 状态码
        correlate: Callable[[], bool],       # 跑一片关联，返回是否还有积压
        clock: FakeClock,
        start: datetime,
    ) -> None:
        self._post = post
        self._correlate = correlate
        self._clock = clock
        self._start = start

    def play(self, scenario: Scenario, after_post: Callable[[Step], None] | None = None) -> None:
        """回放整个场景。after_post 在每个请求落库之后、关联之前调用：
        这时告警还在队列里（守恒里的"待定"），场景测试在这里检查中途的守恒。"""
        for step in scenario.steps:
            self._advance_to(step.at)
            path, body = render_body(step, self._start)
            status = self._post(path, body)
            if status != 200:
                raise RuntimeError(f"{scenario.name}: {path} at +{step.at} returned HTTP {status}")
            if after_post is not None:
                after_post(step)
            self._settle()
        self._advance_to(scenario.until)

    def _advance_to(self, offset: timedelta) -> None:
        target = self._start + offset
        while self._clock.now() < target:
            self._clock.advance(min(SETTLE_EVERY, target - self._clock.now()).total_seconds())
            self._settle()

    def _settle(self) -> None:
        """把关联跑到没有积压为止。"""
        while self._correlate():
            pass
