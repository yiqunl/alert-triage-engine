"""Alertmanager webhook 转换的单元测试。"""

from datetime import datetime, timedelta, timezone

import pytest

from alert_triage.clock import FakeClock
from alert_triage.ingest.alertmanager import InvalidWebhook, parse_webhook
from alert_triage.ingest.model import Alert, Rejection
from alert_triage.ingest.quality import CLOCK_SUSPECT, label_hash

NOW = datetime(2026, 12, 9, 10, 5, tzinfo=timezone.utc)


def make_alert(**overrides):
    """一条典型的 Alertmanager 告警，可按需覆盖字段。"""
    alert = {
        "status": "firing",
        "labels": {
            "alertname": "HighErrorRate",
            "service": "checkout-api",
            "severity": "critical",
            "instance": "10.0.3.17:8080",
            "pod": "checkout-api-7d9f-x2k4p",
        },
        "annotations": {"summary": "5xx rate above 5% for 5m"},
        "startsAt": "2026-12-09T10:04:00Z",
        "endsAt": "0001-01-01T00:00:00Z",
        "fingerprint": "a1b2c3d4e5f60718",
    }
    alert.update(overrides)
    return alert


def webhook(*alerts):
    return {
        "receiver": "alert-triage",
        "status": "firing",
        "groupLabels": {"alertname": "HighErrorRate"},
        "commonLabels": {"service": "checkout-api"},
        "alerts": list(alerts),
    }


def parse(body):
    return parse_webhook(body, source="prom-prod-east", clock=FakeClock(NOW))


# ---------- 正常转换 ----------

def test_firing_alert_is_converted():
    [alert] = parse(webhook(make_alert()))
    assert isinstance(alert, Alert)
    assert alert.status == "firing"
    assert alert.labels["service"] == "checkout-api"
    assert alert.labels["pod"] == "checkout-api-7d9f-x2k4p"  # 高基数标签保留在明细里
    assert alert.annotations == {"summary": "5xx rate above 5% for 5m"}
    assert alert.starts_at == datetime(2026, 12, 9, 10, 4, tzinfo=timezone.utc)
    assert alert.ends_at is None  # 0001-01-01 表示还没结束
    assert alert.source == "prom-prod-east"
    assert alert.received_at == NOW
    assert alert.quality_flags == ()
    assert alert.source_fingerprint == "a1b2c3d4e5f60718"


def test_label_hash_is_computed_by_us_not_taken_from_sender():
    [alert] = parse(webhook(make_alert()))
    assert alert.label_hash == label_hash(make_alert()["labels"])
    assert alert.label_hash != alert.source_fingerprint


def test_resolved_alert_uses_ends_at_as_event_time():
    raw = make_alert(status="resolved", endsAt="2026-12-09T10:05:00Z")
    [alert] = parse(webhook(raw))
    assert alert.ends_at == datetime(2026, 12, 9, 10, 5, tzinfo=timezone.utc)
    assert alert.event_time == alert.ends_at


def test_non_utc_time_is_converted_to_utc():
    [alert] = parse(webhook(make_alert(startsAt="2026-12-09T18:04:00+08:00")))
    assert alert.starts_at == datetime(2026, 12, 9, 10, 4, tzinfo=timezone.utc)
    assert alert.starts_at.utcoffset() == timedelta(0)


def test_nanosecond_precision_time_is_accepted():
    # Alertmanager 的时间可能带 9 位小数
    [alert] = parse(webhook(make_alert(startsAt="2026-12-09T10:04:00.123456789Z")))
    assert isinstance(alert, Alert)


def test_missing_annotations_and_ends_at_are_ok():
    raw = make_alert()
    del raw["annotations"]
    del raw["endsAt"]
    [alert] = parse(webhook(raw))
    assert alert.annotations == {}
    assert alert.ends_at is None


def test_group_level_fields_are_not_kept():
    [alert] = parse(webhook(make_alert()))
    assert "receiver" not in alert.labels
    assert "groupLabels" not in alert.annotations


# ---------- 拒绝 ----------

@pytest.mark.parametrize("missing", ["service", "alertname"])
def test_missing_required_label_is_rejected(missing):
    raw = make_alert()
    del raw["labels"][missing]
    [result] = parse(webhook(raw))
    assert isinstance(result, Rejection)
    assert missing in result.reason


@pytest.mark.parametrize(
    "overrides",
    [
        {"startsAt": None},
        {"startsAt": "not-a-time"},
        {"startsAt": "2026-12-09T10:04:00"},  # 没有时区
        {"status": "pending"},
        {"labels": "not-an-object"},
        {"labels": {"service": "a", "alertname": "b", "count": 3}},  # 值不是字符串
        {"annotations": ["not", "an", "object"]},
    ],
)
def test_invalid_alert_is_rejected(overrides):
    [result] = parse(webhook(make_alert(**overrides)))
    assert isinstance(result, Rejection)
    assert result.index == 0


def test_bad_alert_does_not_affect_others():
    bad = make_alert()
    del bad["labels"]["service"]
    results = parse(webhook(make_alert(), bad, make_alert(status="resolved")))
    assert [type(r) for r in results] == [Alert, Rejection, Alert]
    assert results[1].index == 1


def test_empty_alert_list_gives_empty_result():
    assert parse(webhook()) == []


@pytest.mark.parametrize("body", [None, [], {}, {"alerts": "x"}])
def test_unrecognizable_body_raises(body):
    with pytest.raises(InvalidWebhook):
        parse(body)


# ---------- 质量标记 ----------

def test_future_timestamp_is_flagged_but_accepted():
    [alert] = parse(webhook(make_alert(startsAt="2026-12-09T10:10:00Z")))
    assert isinstance(alert, Alert)
    assert alert.quality_flags == (CLOCK_SUSPECT,)


def test_long_running_firing_alert_is_not_flagged():
    # 持续了一小时的故障被重复发送，startsAt 是一小时前，这是正常的
    [alert] = parse(webhook(make_alert(startsAt="2026-12-09T09:00:00Z")))
    assert isinstance(alert, Alert)
    assert alert.quality_flags == ()


def test_resolved_with_old_start_is_not_flagged():
    raw = make_alert(
        status="resolved",
        startsAt="2026-12-09T08:00:00Z",
        endsAt="2026-12-09T10:04:30Z",
    )
    [alert] = parse(webhook(raw))
    assert alert.quality_flags == ()


def test_resolved_with_future_end_is_clock_suspect():
    # resolved 按恢复时间判断：恢复时间在未来，说明发送方时钟有问题
    raw = make_alert(
        status="resolved",
        startsAt="2026-12-09T10:00:00Z",
        endsAt="2026-12-09T10:30:00Z",
    )
    [alert] = parse(webhook(raw))
    assert alert.quality_flags == (CLOCK_SUSPECT,)
