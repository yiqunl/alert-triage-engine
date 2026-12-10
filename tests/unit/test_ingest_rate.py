"""接入速率：最近 60 秒每秒平均接收条数。"""

from datetime import datetime, timezone

from alert_triage.clock import FakeClock
from alert_triage.ingest.rate import IngestRate

T0 = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)


def test_no_requests_is_zero():
    assert IngestRate(FakeClock(T0)).per_second() == 0


def test_average_over_sixty_seconds():
    clock = FakeClock(T0)
    rate = IngestRate(clock)
    rate.record(30)
    clock.advance(10)
    rate.record(90)
    assert rate.per_second() == 2.0


def test_request_exactly_sixty_seconds_ago_has_left_the_window():
    clock = FakeClock(T0)
    rate = IngestRate(clock)
    rate.record(60)
    clock.advance(59.999)
    assert rate.per_second() == 1.0
    clock.advance(0.001)
    assert rate.per_second() == 0
