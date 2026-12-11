"""后台关联循环：每一片的预算、tick 的间隔、出错隔离、循环的启动与取消。"""

import asyncio
from datetime import datetime, timezone

from alert_triage.clock import FakeClock
from alert_triage.correlate.runner import DRAIN_BUDGET, CorrelationRunner

T0 = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)


class FakeEngine:
    def __init__(self, backlog=0, fail=None):
        self.backlog = backlog
        self.fail = fail
        self.drains: list[int] = []
        self.ticks = 0

    def drain(self, max_fingerprints=None):
        self.drains.append(max_fingerprints)
        if self.fail == "drain":
            raise RuntimeError("boom")
        self.backlog = max(0, self.backlog - max_fingerprints)

    def tick(self):
        self.ticks += 1
        if self.fail == "tick":
            raise RuntimeError("boom")

    @property
    def queue_depth(self):
        return self.backlog


class FakeNotifier:
    def __init__(self, backlog=0, fail=False):
        self.backlog = backlog
        self.fail = fail
        self.runs = 0

    def run(self):
        self.runs += 1
        if self.fail:
            raise RuntimeError("boom")
        self.backlog = max(0, self.backlog - 1)
        return self.backlog > 0


def test_step_drains_one_budget_and_reports_backlog():
    engine = FakeEngine(backlog=DRAIN_BUDGET + 1)
    runner = CorrelationRunner(engine, FakeNotifier(), FakeClock(T0))
    assert runner.step() is True
    assert engine.drains == [DRAIN_BUDGET]
    assert runner.step() is False


def test_tick_runs_at_most_once_per_second():
    clock = FakeClock(T0)
    engine = FakeEngine()
    runner = CorrelationRunner(engine, FakeNotifier(), clock)
    runner.step()
    runner.step()
    assert engine.ticks == 1
    clock.advance(0.999)
    runner.step()
    assert engine.ticks == 1
    clock.advance(0.001)
    runner.step()
    assert engine.ticks == 2


def test_errors_are_counted_not_raised():
    for fail in ("drain", "tick"):
        runner = CorrelationRunner(FakeEngine(fail=fail), FakeNotifier(), FakeClock(T0))
        runner.step()
        assert runner.errors == 1


def test_loop_keeps_going_while_there_is_backlog_and_stops_when_cancelled():
    engine = FakeEngine(backlog=3 * DRAIN_BUDGET)
    runner = CorrelationRunner(engine, FakeNotifier(), FakeClock(T0))

    async def main():
        task = asyncio.create_task(runner.run(interval=3600))
        for _ in range(5):  # 只是让出事件循环，不等待真实时间
            await asyncio.sleep(0)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(main())
    # 有积压时每一片之后只让出一次就继续；第 3 片清空积压，之后进入长等待，不再 drain
    assert engine.drains == [DRAIN_BUDGET] * 3


def test_notifier_runs_every_step_after_correlation():
    notifier = FakeNotifier()
    runner = CorrelationRunner(FakeEngine(), notifier, FakeClock(T0))
    runner.step()
    runner.step()
    assert notifier.runs == 2


def test_notifier_backlog_keeps_the_loop_going():
    runner = CorrelationRunner(FakeEngine(), FakeNotifier(backlog=3), FakeClock(T0))
    assert [runner.step() for _ in range(3)] == [True, True, False]


def test_notifier_errors_are_counted_and_correlation_still_runs():
    engine = FakeEngine(backlog=1)
    runner = CorrelationRunner(engine, FakeNotifier(fail=True), FakeClock(T0))
    runner.step()
    assert (runner.errors, engine.drains) == (1, [DRAIN_BUDGET])
