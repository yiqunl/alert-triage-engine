"""后台关联循环：在服务里驱动 CorrelationEngine 的 drain() 和 tick()。

和接入跑在同一个事件循环线程里、共用同一个 SQLite 连接（Colin 的决定）：
- SQLite 本来只允许一个写入者，接入已经是"所有请求共用一个连接"，关联加进来不损失并发；
- drain / tick 是同步代码，一片执行完之前不会被接入请求打断，内存队列不需要加锁。
代价是关联和接入共用一个 CPU 线程，所以每一片最多处理 DRAIN_BUDGET 个指纹就让出事件循环：
风暴时接入不会被长时间卡住，积压体现为队列等待时间上升（/health 可见）。

出错不让整个关联停下来：某个指纹处理失败时，它的事务已回滚、告警仍待定、已出队（见 engine.drain），
这里记日志、错误计数加一，继续处理别的指纹；它在下一条告警到来或重启时由 recover() 重做。
"""

import asyncio
import logging
from datetime import datetime, timedelta

from alert_triage.clock import Clock
from alert_triage.correlate.engine import CorrelationEngine
from alert_triage.notify.notifier import Notifier

DRAIN_BUDGET = 100                 # 每一片最多处理的指纹数，之后让出事件循环
TICK_EVERY = timedelta(seconds=1)  # tick() 的间隔：hold、静默期、flapping 都是分钟级，1 秒足够精确

log = logging.getLogger(__name__)


class CorrelationRunner:
    def __init__(self, engine: CorrelationEngine, notifier: Notifier, clock: Clock) -> None:
        self.engine = engine
        self.notifier = notifier
        self._clock = clock
        self.errors = 0  # 处理失败的次数（/health 自监控）
        self._last_tick: datetime | None = None

    def step(self) -> bool:
        """跑一片：drain 最多 DRAIN_BUDGET 个指纹；距上次 tick 满 TICK_EVERY 就 tick 一次；
        再把这些变化交给通知器（时间线当发件箱）。
        出错只记日志和计数，不往外抛。返回是否还有积压。测试直接调用它，不跑后台循环。"""
        try:
            self.engine.drain(max_fingerprints=DRAIN_BUDGET)
        except Exception:
            self.errors += 1
            log.exception("correlate: failed to process a fingerprint; its alerts stay pending")

        now = self._clock.now()
        if self._last_tick is None or now - self._last_tick >= TICK_EVERY:
            self._last_tick = now
            try:
                self.engine.tick()
            except Exception:
                self.errors += 1
                log.exception("correlate: tick failed; it will run again on the next step")

        notify_backlog = False
        try:
            notify_backlog = self.notifier.run()
        except Exception:
            self.errors += 1
            log.exception("notify: failed; the same timeline entries are retried on the next step")
        return self.engine.queue_depth > 0 or notify_backlog

    async def run(self, interval: float) -> None:
        """后台循环，直到被取消。有积压时只让出一次事件循环就继续，没有积压时等 interval 秒。"""
        while True:
            backlog = self.step()
            await asyncio.sleep(0 if backlog else interval)
