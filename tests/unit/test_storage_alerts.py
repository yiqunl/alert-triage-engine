"""AlertRepository 的单元测试（内存数据库）。"""

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from alert_triage.fingerprint.compute import FingerprintResult
from alert_triage.ingest.model import Alert
from alert_triage.ingest.quality import CLOCK_SUSPECT, label_hash
from alert_triage.storage.alerts import CONSERVATION_PARTS, AlertRepository
from alert_triage.storage.sqlite import connect

T0 = datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc)
FP = FingerprintResult("fp-checkout-5xx", "default", 1)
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
    assert repo.save(alert, FP) == "accepted"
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
    repo.save(alert, FP)
    later = replace(alert, received_at=alert.received_at + timedelta(minutes=1))
    assert repo.save(later, FP) == "duplicate"
    s = stored(repo, alert)
    assert s.delivery_count == 2
    assert s.last_received_at == later.received_at
    assert s.alert.received_at == alert.received_at  # 第一次收到的时间不变
    assert conn.execute("SELECT COUNT(*) FROM alerts").fetchone()[0] == 1


def test_out_of_order_redelivery_does_not_move_time_back(repo):
    alert = make_alert()
    repo.save(alert, FP)
    earlier = replace(alert, received_at=alert.received_at - timedelta(seconds=3))
    repo.save(earlier, FP)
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
    repo.save(make_alert(), FP)
    assert repo.save(make_alert(**change), FP) == "accepted"


# ---------- 计数 ----------

def test_rejection_is_counted(repo):
    repo.save_batch("prom-prod-east", [], rejected=1)
    c = repo.counters()
    assert c["rejected"] == 1
    assert c["received"] == 1


def test_counters_are_zero_when_empty(repo):
    assert repo.counters() == {"received": 0, "accepted": 0, "duplicate": 0, "rejected": 0}


def test_counters_are_split_by_source(repo):
    repo.save(make_alert(source="east"), FP)
    repo.save(make_alert(source="east"), FP)
    repo.save_batch("west", [], rejected=1)
    assert repo.counters("east") == {"received": 2, "accepted": 1, "duplicate": 1, "rejected": 0}
    assert repo.counters("west") == {"received": 1, "accepted": 0, "duplicate": 0, "rejected": 1}
    assert repo.counters() == {"received": 3, "accepted": 1, "duplicate": 1, "rejected": 1}


def test_counters_by_source_lists_every_source(repo):
    repo.save(make_alert(source="east"), FP)
    repo.save_batch("west", [], rejected=1)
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
        repo.save(alert, FP)
    repo.save_batch("prom-prod-east", [], rejected=1)
    repo.save(make_alert(status="resolved", ends_at=T0 + timedelta(minutes=5)), FP)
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


# ---------- 指纹与关联结果 ----------

def test_new_alert_stores_fingerprint_and_is_pending(repo):
    alert = make_alert()
    repo.save(alert, FP)
    s = stored(repo, alert)
    assert s.fingerprint == FP
    assert (s.outcome, s.incident_id) == (None, None)


def test_duplicate_keeps_the_first_fingerprint(repo):
    """规则中途重新加载过，重复投递也不改指纹：保留第一次收到时的结果。"""
    alert = make_alert()
    repo.save(alert, FP)
    newer = FingerprintResult("fp-after-reload", "checkout-by-region", 2)
    assert repo.save(replace(alert, received_at=T0 + timedelta(minutes=1)), newer) == "duplicate"
    assert stored(repo, alert).fingerprint == FP


def test_outcome_only_accepts_known_values(repo, conn):
    import sqlite3
    repo.save(make_alert(), FP)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE alerts SET outcome = 'dropped'")


def test_incident_id_must_reference_an_incident(repo, conn):
    import sqlite3
    repo.save(make_alert(), FP)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE alerts SET incident_id = 999")


# ---------- 守恒（根目录第 16 条） ----------

def assert_conservation_holds(repo):
    c = repo.conservation()
    assert c["received"] == sum(c[part] for part in CONSERVATION_PARTS)


def test_conservation_on_empty_db(repo):
    assert repo.conservation() == {
        "received": 0, "rejected": 0, "duplicate": 0, "suppressed": 0, "attached": 0, "pending": 0,
    }


def test_conservation_counts_every_category(repo, conn):
    a = make_alert()
    b = make_alert(label_hash=label_hash({**LABELS, "pod": "p2"}))
    c = make_alert(label_hash=label_hash({**LABELS, "pod": "p3"}))
    for alert in (a, a, b, c):
        repo.save(alert, FP)
    repo.save_batch("prom-prod-west", [], rejected=1)  # 另一个来源，也计入汇总
    # 模拟 correlate 的处理结果（真正的写入接口在增量 2）
    conn.execute("UPDATE alerts SET outcome = 'suppressed' WHERE label_hash = ?", (b.label_hash,))
    conn.execute(
        "INSERT INTO incidents (fingerprint, service, alertname, status, severity, opened_at,"
        " fingerprint_rule_id, fingerprint_rule_version) VALUES ('f', 's', 'a', 'open', 'P3', 't', 'default', 1)"
    )
    conn.execute("UPDATE alerts SET outcome = 'attached', incident_id = 1 WHERE label_hash = ?", (c.label_hash,))
    assert repo.conservation() == {
        "received": 5, "rejected": 1, "duplicate": 1, "suppressed": 1, "attached": 1, "pending": 1,
    }
    assert_conservation_holds(repo)


@pytest.mark.parametrize("query", [
    # correlate：某指纹下待定的告警
    "SELECT id FROM alerts WHERE fingerprint = 'f' AND outcome IS NULL",
    # 崩溃恢复：所有待定的告警涉及哪些指纹
    "SELECT DISTINCT fingerprint FROM alerts WHERE outcome IS NULL",
])
def test_correlate_queries_use_the_fingerprint_index(conn, query):
    plan = " ".join(row[-1] for row in conn.execute("EXPLAIN QUERY PLAN " + query))
    assert "alerts_by_fingerprint" in plan


# ---------- 一个请求一个事务 ----------

def test_save_batch_returns_outcomes_in_order_and_counts_once(repo, conn):
    a = make_alert()
    b = make_alert(label_hash=label_hash({**LABELS, "pod": "p2"}))
    outcomes = repo.save_batch("prom-prod-east", [(a, FP), (b, FP), (a, FP)], rejected=2)
    assert outcomes == ["accepted", "accepted", "duplicate"]
    assert repo.counters() == {"received": 5, "accepted": 2, "duplicate": 1, "rejected": 2}
    assert_consistent(repo, conn)


def test_empty_batch_changes_nothing(repo):
    assert repo.save_batch("prom-prod-east", []) == []
    assert repo.counters_by_source() == {}


def test_failure_mid_batch_rolls_back_alerts_and_counters(repo, conn, monkeypatch):
    import sqlite3
    a = make_alert()
    b = make_alert(label_hash=label_hash({**LABELS, "pod": "p2"}))
    real = AlertRepository._save_one

    def fail_on_b(self, alert, fp):
        if alert.label_hash == b.label_hash:
            raise sqlite3.OperationalError("disk I/O error")
        return real(self, alert, fp)

    monkeypatch.setattr(AlertRepository, "_save_one", fail_on_b)
    with pytest.raises(sqlite3.OperationalError):
        repo.save_batch("prom-prod-east", [(a, FP), (b, FP)])
    assert stored(repo, a) is None
    assert repo.conservation()["received"] == 0


def test_recovery_query_uses_the_partial_incident_index(conn):
    """8c 的"仍在 firing 的成员数"要走 alerts_by_incident（部分索引，只收已归入事件的告警）。"""
    sql = (
        "SELECT COUNT(*) FROM alerts AS a WHERE a.incident_id = 1 AND a.status = 'firing'"
        " AND a.id = (SELECT MAX(b.id) FROM alerts AS b WHERE b.incident_id = a.incident_id"
        " AND b.source = a.source AND b.label_hash = a.label_hash)"
    )
    plan = " ".join(row[-1] for row in conn.execute("EXPLAIN QUERY PLAN " + sql))
    assert "USING INDEX alerts_by_incident (incident_id=?)" in plan
    assert "COVERING INDEX alerts_by_incident (incident_id=? AND source=? AND label_hash=?)" in plan


def test_held_alerts_count_as_pending_and_are_listed_apart(repo):
    """8b 聚合中待定（held）和还没处理（outcome 为空）都算守恒里的"待定"，但分开读取。"""
    a = make_alert()
    b = make_alert(label_hash=label_hash({**LABELS, "pod": "p2"}))
    repo.save(a, FP)
    repo.save(b, FP)
    repo.hold(1)  # 第一条留在聚合里

    assert [s.id for s in repo.held(FP.fingerprint)] == [1]
    assert [s.id for s in repo.pending(FP.fingerprint)] == [2]
    assert repo.pending_fingerprints() == [FP.fingerprint]  # 崩溃恢复要把 held 的指纹也重新入队
    assert repo.conservation()["pending"] == 2


def test_only_held_alerts_still_make_a_fingerprint_pending(repo):
    repo.save(make_alert(), FP)
    repo.hold(1)
    assert repo.pending(FP.fingerprint) == []
    assert repo.pending_fingerprints() == [FP.fingerprint]


def test_member_firings_query_uses_the_incident_index(conn):
    sql = (
        "SELECT COUNT(*) FROM alerts WHERE incident_id = 1 AND source = 's' AND label_hash = 'h'"
        " AND status = 'firing' AND first_received_at > 't'"
    )
    plan = " ".join(row[-1] for row in conn.execute("EXPLAIN QUERY PLAN " + sql))
    assert "alerts_by_incident (incident_id=? AND source=? AND label_hash=?)" in plan
