"""可嵌套事务 transaction() 的单元测试，用文件数据库：提交与否要从另一个连接看出来。"""

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from alert_triage.fingerprint.compute import FingerprintResult
from alert_triage.incidents.service import IncidentService
from alert_triage.ingest.model import Alert
from alert_triage.ingest.quality import label_hash
from alert_triage.storage.alerts import AlertRepository
from alert_triage.storage.incidents import IncidentRepository
from alert_triage.storage.sqlite import connect, transaction

T0 = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)
LABELS = {"alertname": "HighLatency", "service": "checkout-api", "pod": "p1"}
FP = FingerprintResult("fp-checkout-latency", "default", 1)


class Boom(Exception):
    pass


@pytest.fixture
def db(tmp_path):
    return str(tmp_path / "t.db")


@pytest.fixture
def conn(db):
    c = connect(db)
    yield c
    c.close()


def committed(db, sql):
    """从另一个连接读：只能看到已提交的数据。"""
    other = sqlite3.connect(db)
    try:
        return other.execute(sql).fetchone()[0]
    finally:
        other.close()


def make_alert() -> Alert:
    return Alert(
        status="firing", labels=dict(LABELS), annotations={}, starts_at=T0, ends_at=None,
        source="prom", label_hash=label_hash(LABELS), received_at=T0 + timedelta(seconds=5),
        quality_flags=(), source_ref=None,
    )


def open_incident(conn):
    return IncidentService(IncidentRepository(conn)).open(
        fingerprint=FP.fingerprint, service="checkout-api", alertname="HighLatency",
        severity="P3", fingerprint_rule=("default", 1), now=T0,
    )


def test_single_call_commits_on_its_own(db, conn):
    with transaction(conn):
        conn.execute("CREATE TABLE t (x)")
        conn.execute("INSERT INTO t VALUES (1)")
    assert committed(db, "SELECT COUNT(*) FROM t") == 1
    assert not conn.in_transaction


def test_nested_calls_commit_only_at_the_outermost(db, conn):
    conn.execute("CREATE TABLE t (x)")
    with transaction(conn):
        with transaction(conn):
            conn.execute("INSERT INTO t VALUES (1)")
        # 内层结束时没有提交：另一个连接还看不到
        assert committed(db, "SELECT COUNT(*) FROM t") == 0
        conn.execute("INSERT INTO t VALUES (2)")
    assert committed(db, "SELECT COUNT(*) FROM t") == 2


def test_error_rolls_back_everything_and_reraises(db, conn):
    conn.execute("CREATE TABLE t (x)")
    with pytest.raises(Boom):
        with transaction(conn):
            with transaction(conn):
                conn.execute("INSERT INTO t VALUES (1)")
            conn.execute("INSERT INTO t VALUES (2)")
            raise Boom
    assert committed(db, "SELECT COUNT(*) FROM t") == 0
    assert conn.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 0
    assert not conn.in_transaction


def test_error_in_inner_rolls_back_the_outer_work_too(db, conn):
    conn.execute("CREATE TABLE t (x)")
    with pytest.raises(Boom):
        with transaction(conn):
            conn.execute("INSERT INTO t VALUES (1)")
            with transaction(conn):
                raise Boom
    assert committed(db, "SELECT COUNT(*) FROM t") == 0


def test_transaction_works_again_after_a_rollback(db, conn):
    conn.execute("CREATE TABLE t (x)")
    with pytest.raises(Boom):
        with transaction(conn):
            raise Boom
    with transaction(conn):
        conn.execute("INSERT INTO t VALUES (1)")
    assert committed(db, "SELECT COUNT(*) FROM t") == 1


# ---------- 这个工具要解决的场景：跨 repository 的一个事务 ----------

def test_incident_and_alert_writes_commit_together(db, conn):
    with transaction(conn):
        open_incident(conn)
        AlertRepository(conn).save_batch("prom", [(make_alert(), FP)])
        assert committed(db, "SELECT COUNT(*) FROM incidents") == 0  # 还没提交
    assert committed(db, "SELECT COUNT(*) FROM incidents") == 1
    assert committed(db, "SELECT COUNT(*) FROM alerts") == 1
    assert committed(db, "SELECT COUNT(*) FROM incident_timeline") == 1


def test_crash_between_incident_and_alert_writes_leaves_neither(db, conn):
    """模拟 correlate 开了事件、还没写告警 outcome 就出错：两边都不应留下。"""
    with pytest.raises(Boom):
        with transaction(conn):
            open_incident(conn)
            AlertRepository(conn).save_batch("prom", [(make_alert(), FP)])
            raise Boom
    for table in ("incidents", "incident_timeline", "alerts", "ingest_counters"):
        assert committed(db, f"SELECT COUNT(*) FROM {table}") == 0, table
