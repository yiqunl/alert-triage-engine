"""AlertRepository 的单元测试（内存数据库）。"""

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from alert_triage.ingest.model import Alert
from alert_triage.ingest.quality import CLOCK_SUSPECT, label_hash
from alert_triage.storage.alerts import AlertRepository
from alert_triage.storage.sqlite import connect

T0 = datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc)
LABELS = {"alertname": "HighErrorRate", "service": "checkout-api", "pod": "p1"}


def make_alert(**overrides) -> Alert:
    alert = Alert(
        status="firing",
        labels=dict(LABELS),
        annotations={"summary": "5xx above 5%"},
        starts_at=T0,
        ends_at=None,
        source="prom-prod-east",
        label_hash=label_hash(LABELS),
        received_at=T0 + timedelta(seconds=30),
        quality_flags=(),
        source_ref="a1b2c3",
    )
    return replace(alert, **overrides)


@pytest.fixture
def conn():
    c = connect(":memory:")
    yield c
    c.close()


@pytest.fixture
def repo(conn):
    return AlertRepository(conn)


def stored(repo, alert):
    return repo.get(alert.source, alert.label_hash, alert.starts_at, alert.status)


def assert_consistent(repo, conn):
    """计数与 alerts 表一致，且满足守恒关系。"""
    c = repo.counters()
    assert c["received"] == c["accepted"] + c["duplicate"] + c["rejected"]
    rows, extra_deliveries = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(delivery_count - 1), 0) FROM alerts"
    ).fetchone()
    assert c["accepted"] == rows
    assert c["duplicate"] == extra_deliveries


# ---------- 保存与读回 ----------

def test_first_save_is_accepted_and_round_trips(repo):
    alert = make_alert(
        ends_at=T0 + timedelta(minutes=5),
        status="resolved",
        quality_flags=(CLOCK_SUSPECT,),
    )
    assert repo.save(alert) == "accepted"
    s = stored(repo, alert)
    assert s.alert == alert
    assert s.alert.starts_at.utcoffset() == timedelta(0)
    assert s.delivery_count == 1
    assert s.last_received_at == alert.received_at


def test_get_missing_returns_none(repo):
    assert stored(repo, make_alert()) is None


# ---------- 判重 ----------

def test_redelivery_is_duplicate(repo, conn):
    alert = make_alert()
    repo.save(alert)
    later = replace(alert, received_at=alert.received_at + timedelta(minutes=1))
    assert repo.save(later) == "duplicate"
    s = stored(repo, alert)
    assert s.delivery_count == 2
    assert s.last_received_at == later.received_at
    assert s.alert.received_at == alert.received_at  # 第一次收到的时间不变
    assert conn.execute("SELECT COUNT(*) FROM alerts").fetchone()[0] == 1


def test_out_of_order_redelivery_does_not_move_time_back(repo):
    alert = make_alert()
    repo.save(alert)
    earlier = replace(alert, received_at=alert.received_at - timedelta(seconds=3))
    repo.save(earlier)
    assert stored(repo, alert).last_received_at == alert.received_at


@pytest.mark.parametrize(
    "change",
    [
        {"status": "resolved", "ends_at": T0 + timedelta(minutes=5)},  # 恢复通知
        {"starts_at": T0 + timedelta(hours=1)},  # 恢复后又出问题
        {"source": "prom-prod-west"},  # 不同来源
        {"label_hash": label_hash({**LABELS, "pod": "p2"})},  # 不同 pod
    ],
)
def test_different_identity_is_a_new_alert(repo, change):
    repo.save(make_alert())
    assert repo.save(make_alert(**change)) == "accepted"


# ---------- 计数 ----------

def test_rejection_is_counted(repo):
    repo.record_rejection("prom-prod-east")
    c = repo.counters()
    assert c["rejected"] == 1
    assert c["received"] == 1


def test_counters_are_zero_when_empty(repo):
    assert repo.counters() == {"received": 0, "accepted": 0, "duplicate": 0, "rejected": 0}


def test_counters_are_split_by_source(repo):
    repo.save(make_alert(source="east"))
    repo.save(make_alert(source="east"))
    repo.record_rejection("west")
    assert repo.counters("east") == {"received": 2, "accepted": 1, "duplicate": 1, "rejected": 0}
    assert repo.counters("west") == {"received": 1, "accepted": 0, "duplicate": 0, "rejected": 1}
    assert repo.counters() == {"received": 3, "accepted": 1, "duplicate": 1, "rejected": 1}


def test_counters_by_source_lists_every_source(repo):
    repo.save(make_alert(source="east"))
    repo.record_rejection("west")
    assert repo.counters_by_source() == {
        "east": {"received": 1, "accepted": 1, "duplicate": 0, "rejected": 0},
        "west": {"received": 1, "accepted": 0, "duplicate": 0, "rejected": 1},
    }


def test_counters_by_source_is_empty_when_no_traffic(repo):
    assert repo.counters_by_source() == {}


def test_mixed_traffic_keeps_counters_consistent(repo, conn):
    a = make_alert()
    b = make_alert(label_hash=label_hash({**LABELS, "pod": "p2"}))
    for alert in (a, a, a, b, b):
        repo.save(alert)
    repo.record_rejection("prom-prod-east")
    repo.save(make_alert(status="resolved", ends_at=T0 + timedelta(minutes=5)))
    assert repo.counters() == {"received": 7, "accepted": 3, "duplicate": 3, "rejected": 1}
    assert_consistent(repo, conn)


# ---------- 建表 ----------

def test_connect_is_idempotent(tmp_path):
    path = str(tmp_path / "alerts.db")
    connect(path).close()
    conn = connect(path)  # 第二次建表不报错
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    conn.close()


def test_connect_uses_synchronous_normal(tmp_path):
    conn = connect(str(tmp_path / "alerts.db"))
    # synchronous 的取值：0 = OFF，1 = NORMAL，2 = FULL
    assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1
    conn.close()
