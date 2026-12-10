"""label_hash 与质量标记的单元测试。"""

from datetime import datetime, timedelta, timezone

from alert_triage.ingest.quality import (
    CLOCK_SUSPECT,
    FUTURE_TOLERANCE,
    label_hash,
    quality_flags,
)

NOW = datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc)


# ---------- label_hash ----------

def test_label_order_does_not_change_hash():
    a = {"service": "checkout-api", "alertname": "HighErrorRate", "pod": "p1"}
    b = {"pod": "p1", "alertname": "HighErrorRate", "service": "checkout-api"}
    assert label_hash(a) == label_hash(b)


def test_any_label_value_change_changes_hash():
    base = {"service": "checkout-api", "alertname": "HighErrorRate", "pod": "p1"}
    other_pod = {**base, "pod": "p2"}
    assert label_hash(base) != label_hash(other_pod)


def test_extra_label_changes_hash():
    base = {"service": "checkout-api", "alertname": "HighErrorRate"}
    assert label_hash(base) != label_hash({**base, "env": "prod"})


def test_key_value_boundary_is_unambiguous():
    # 拼接方式不当时，{"a": "b,c"} 和 {"a": "b", "c": ""} 之类可能撞车
    assert label_hash({"a": "b,c"}) != label_hash({"a": "b", "c": ""})


# ---------- quality_flags ----------

def test_on_time_event_has_no_flags():
    assert quality_flags(NOW, NOW) == ()


def test_slightly_future_within_tolerance_is_ok():
    assert quality_flags(NOW + FUTURE_TOLERANCE, NOW) == ()


def test_future_beyond_tolerance_is_clock_suspect():
    event = NOW + FUTURE_TOLERANCE + timedelta(seconds=1)
    assert quality_flags(event, NOW) == (CLOCK_SUSPECT,)


def test_old_event_is_not_flagged():
    # 告警是状态：一个已经持续了一天的故障，startsAt 就是一天前，这是正常的
    assert quality_flags(NOW - timedelta(days=1), NOW) == ()
