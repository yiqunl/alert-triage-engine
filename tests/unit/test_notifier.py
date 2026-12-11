"""通知器：时间线当发件箱——游标、同一事务、不重复不漏、收件团队与版本、JSONL 输出。"""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from alert_triage.clock import FakeClock
from alert_triage.incidents import model as m
from alert_triage.incidents.service import IncidentService
from alert_triage.notify import notifier as notifier_module
from alert_triage.notify.notifier import Notifier
from alert_triage.notify.teams import RuleBook as TeamsRuleBook
from alert_triage.storage.incidents import IncidentRepository
from alert_triage.storage.notifications import NotificationRepository
from alert_triage.storage.rules import RuleHistoryRepository
from alert_triage.storage.sqlite import connect

T0 = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)
TEAMS_FILE = Path(__file__).parents[2] / "rules" / "teams.toml"


@pytest.fixture
def db(tmp_path):
    return str(tmp_path / "n.db")


@pytest.fixture
def conn(db):
    c = connect(db)
    yield c
    c.close()


@pytest.fixture
def clock():
    return FakeClock(T0)


@pytest.fixture
def svc(conn):
    return IncidentService(IncidentRepository(conn))


def make_notifier(conn, clock, output=None):
    teams = TeamsRuleBook(TEAMS_FILE, RuleHistoryRepository(conn), clock.now())
    return Notifier(conn, teams, clock, output)


@pytest.fixture
def notifier(conn, clock):
    return make_notifier(conn, clock)


@pytest.fixture
def repo(conn):
    return NotificationRepository(conn)


def open_incident(svc, service="orders-db", severity="P1", now=T0):
    return svc.open(fingerprint=f"fp-{service}", service=service, alertname="ReplicationLagHigh",
                    severity=severity, fingerprint_rule=("default", 3), now=now)


def test_nothing_new_does_nothing(notifier, repo):
    assert notifier.run() is False
    assert repo.all() == []


def test_opened_incident_is_sent_to_its_team_with_the_teams_version(svc, notifier, repo):
    open_incident(svc)
    notifier.run()
    [n] = repo.all()
    assert (n.outcome, n.level, n.teams, n.kind, n.teams_version) == ("sent", "page", ("payments",), m.OPENED, 1)


def test_each_timeline_entry_is_handled_once(svc, notifier, repo, conn):
    open_incident(svc)
    notifier.run()
    notifier.run()
    assert len(repo.all()) == 1
    # 游标停在最后一条时间线上，没有通知的条目也推进
    assert repo.cursor() == conn.execute("SELECT MAX(id) FROM incident_timeline").fetchone()[0]


def test_entries_that_need_no_notification_only_move_the_cursor(svc, notifier, repo):
    incident = open_incident(svc)
    svc.ack(incident, actor="colin", now=T0)
    notifier.run()
    assert [n.kind for n in repo.all()] == [m.OPENED]


def test_suppressed_decisions_are_recorded_with_a_reason(svc, notifier, repo):
    incident = svc.mark_recovered(open_incident(svc), now=T0)
    svc.clear_recovered(incident, now=T0 + timedelta(minutes=1))
    notifier.run()
    assert repo.suppressed_by_reason() == {"flap_in_quiet_period": 1}
    assert repo.sent_by_level() == {"page": 1}


def test_resolved_goes_to_every_team_notified_before(svc, notifier, repo, clock):
    root = open_incident(svc)
    notifier.run()
    svc.resolve(root, actor="colin", now=T0 + timedelta(minutes=10))
    notifier.run()
    resolved = [n for n in repo.all() if n.kind == m.RESOLVED]
    assert [(n.level, n.teams) for n in resolved] == [("info", ("payments",))]


def test_awaiting_manual_resolve_names_who_acked(svc, notifier, repo):
    incident = svc.ack(open_incident(svc), actor="colin", now=T0)
    incident = svc.mark_recovered(incident, now=T0 + timedelta(minutes=1))
    svc.await_manual_resolve(incident, now=T0 + timedelta(minutes=6))
    notifier.run()
    [reminder] = [n for n in repo.all() if n.kind == m.AWAITING_MANUAL_RESOLVE]
    assert reminder.level == "ticket" and "acked by colin" in reminder.message


def test_a_failure_mid_batch_records_nothing_and_the_batch_is_retried(svc, notifier, repo, monkeypatch, db):
    open_incident(svc)
    open_incident(svc, service="gateway", severity="P2")
    real = NotificationRepository.record
    calls = {"n": 0}

    def flaky(self, record):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("disk I/O error")
        return real(self, record)

    monkeypatch.setattr(NotificationRepository, "record", flaky)
    with pytest.raises(OSError):
        notifier.run()
    assert (repo.all(), repo.cursor()) == ([], 0)  # 同一个事务：第一条也没留下，游标没动

    monkeypatch.setattr(NotificationRepository, "record", real)
    notifier.run()
    assert [n.teams for n in repo.all()] == [("payments",), ("edge",)]


def test_restart_continues_from_the_cursor(svc, conn, clock, db, repo):
    open_incident(svc)
    make_notifier(conn, clock).run()
    open_incident(svc, service="gateway", severity="P2")
    fresh = connect(db)  # 模拟重启：新的连接、新的通知器
    make_notifier(fresh, clock).run()
    fresh.close()
    assert [n.teams for n in repo.all()] == [("payments",), ("edge",)]


def test_large_backlog_is_handled_in_batches(svc, notifier, repo, monkeypatch):
    monkeypatch.setattr(notifier_module, "BATCH", 2)
    for service in ("a", "b", "c"):
        open_incident(svc, service=service)
    assert notifier.run() is True   # 处理了 2 条，还有
    assert notifier.run() is False
    assert len(repo.all()) == 3


def test_sent_notifications_are_appended_to_the_output_file(svc, conn, clock, tmp_path, repo):
    output = tmp_path / "notifications.jsonl"
    open_incident(svc)
    make_notifier(conn, clock, str(output)).run()
    svc.mark_recovered(open_incident(svc, service="mystery"), now=T0)  # 没有归属 -> 兜底团队；recovered 不通知
    make_notifier(conn, clock, str(output)).run()
    lines = [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()]
    assert [(line["incident"], line["level"], line["teams"]) for line in lines] == [
        ("INC-1", "page", ["payments"]), ("INC-2", "page", ["sre"])]
