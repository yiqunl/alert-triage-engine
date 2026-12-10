"""generic 格式转换的单元测试。"""

from datetime import datetime, timezone

import pytest

from alert_triage.clock import FakeClock
from alert_triage.ingest.generic import parse_generic
from alert_triage.ingest.model import Alert, InvalidBody, Rejection
from alert_triage.ingest.quality import CLOCK_SUSPECT, label_hash

NOW = datetime(2026, 12, 9, 10, 5, tzinfo=timezone.utc)
OCCURRED = int(datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc).timestamp())


def make_item(**overrides):
    item = {
        "event_id": "evt-20261209-000123",
        "service": "payment-db",
        "metric": "replication_lag_seconds",
        "priority": "P2",
        "state": "triggered",
        "occurred_at": OCCURRED,
        "message": "replica lag 45s",
        "tags": {"host": "db-replica-02", "region": "us-east"},
    }
    item.update(overrides)
    return item


def parse(body):
    return parse_generic(body, source="legacy-monitor", clock=FakeClock(NOW))


# ---------- 正常转换 ----------

def test_triggered_item_is_converted():
    [alert] = parse(make_item())
    assert isinstance(alert, Alert)
    assert alert.status == "firing"
    assert alert.labels == {
        "service": "payment-db",
        "alertname": "replication_lag_seconds",
        "severity": "high",
        "host": "db-replica-02",
        "region": "us-east",
    }
    assert alert.annotations == {"summary": "replica lag 45s"}
    assert alert.starts_at == datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc)
    assert alert.ends_at is None
    assert alert.source == "legacy-monitor"
    assert alert.source_ref == "evt-20261209-000123"
    assert alert.label_hash == label_hash(alert.labels)
    assert alert.quality_flags == ()


def test_resolved_uses_occurred_at_for_both_times():
    [alert] = parse(make_item(state="resolved"))
    assert alert.status == "resolved"
    assert alert.starts_at == alert.ends_at == datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    "priority, severity",
    [("P1", "critical"), ("P2", "high"), ("P3", "warning"), ("P4", "info")],
)
def test_priority_maps_to_severity(priority, severity):
    [alert] = parse(make_item(priority=priority))
    assert alert.labels["severity"] == severity


def test_fixed_fields_win_over_tags():
    tags = {"service": "spoofed", "alertname": "spoofed", "severity": "info", "host": "h1"}
    [alert] = parse(make_item(tags=tags))
    assert alert.labels["service"] == "payment-db"
    assert alert.labels["alertname"] == "replication_lag_seconds"
    assert alert.labels["severity"] == "high"
    assert alert.labels["host"] == "h1"


def test_event_id_does_not_affect_identity():
    # 判重只看内容，发送方的 event_id 不参与
    [a] = parse(make_item(event_id="evt-1"))
    [b] = parse(make_item(event_id="evt-2"))
    assert a.label_hash == b.label_hash
    assert a.starts_at == b.starts_at


def test_optional_fields_can_be_missing():
    item = make_item()
    for field in ("event_id", "message", "tags"):
        del item[field]
    [alert] = parse(item)
    assert alert.annotations == {}
    assert alert.source_ref is None
    assert set(alert.labels) == {"service", "alertname", "severity"}


def test_fractional_timestamp_is_accepted():
    [alert] = parse(make_item(occurred_at=OCCURRED + 0.5))
    assert alert.starts_at.microsecond == 500000


def test_list_body_is_converted_item_by_item():
    results = parse([make_item(), make_item(state="resolved")])
    assert [r.status for r in results] == ["firing", "resolved"]


def test_empty_list_gives_empty_result():
    assert parse([]) == []


# ---------- 拒绝 ----------

@pytest.mark.parametrize(
    "overrides",
    [
        {"service": ""},
        {"service": None},
        {"metric": 42},
        {"priority": "P9"},
        {"priority": None},
        {"state": "acknowledged"},
        {"occurred_at": "2026-12-09T10:00:00Z"},  # 不是 Unix 秒
        {"occurred_at": True},
        {"occurred_at": 10**20},  # 超出范围
        {"tags": ["a", "b"]},
        {"tags": {"count": 3}},
    ],
)
def test_invalid_item_is_rejected(overrides):
    [result] = parse(make_item(**overrides))
    assert isinstance(result, Rejection)
    assert result.index == 0


def test_bad_item_does_not_affect_others():
    results = parse([make_item(), make_item(priority="P9"), "not-an-object"])
    assert [type(r) for r in results] == [Alert, Rejection, Rejection]
    assert [r.index for r in results[1:]] == [1, 2]


@pytest.mark.parametrize("body", [None, "text", 42])
def test_unrecognizable_body_raises(body):
    with pytest.raises(InvalidBody):
        parse(body)


# ---------- 质量标记 ----------

def test_future_timestamp_is_clock_suspect():
    future = int(datetime(2026, 12, 9, 11, 0, tzinfo=timezone.utc).timestamp())
    [alert] = parse(make_item(occurred_at=future))
    assert alert.quality_flags == (CLOCK_SUSPECT,)
