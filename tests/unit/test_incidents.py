"""事件状态机与 repository 的单元测试（真实 SQLite，内存库）。"""

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from alert_triage.incidents import model as m
from alert_triage.incidents.model import IncidentLocked, InvalidTransition
from alert_triage.incidents.service import IncidentService
from alert_triage.storage.incidents import IncidentRepository
from alert_triage.storage.sqlite import connect

T0 = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)


def at(minutes):
    return T0 + timedelta(minutes=minutes)


@pytest.fixture
def conn():
    c = connect(":memory:")
    yield c
    c.close()


@pytest.fixture
def repo(conn):
    return IncidentRepository(conn)


@pytest.fixture
def svc(repo):
    return IncidentService(repo)


def open_incident(svc, **overrides):
    kwargs = dict(
        fingerprint="fp-checkout-latency",
        service="checkout-api",
        alertname="HighLatency",
        severity="P3",
        fingerprint_rule=("default", 1),
        now=T0,
    )
    kwargs.update(overrides)
    return svc.open(**kwargs)


def kinds(repo, incident):
    return [e.kind for e in repo.timeline(incident.id)]


# ---------- 开事件 ----------

def test_open_creates_incident_and_first_timeline_entry(svc, repo):
    incident = open_incident(svc, correlate_rule=("node-cpu", 2))
    assert incident.id == 1
    assert incident.display_id == "INC-1"
    assert repo.get(incident.id) == incident
    [entry] = repo.timeline(incident.id)
    assert entry.kind == m.OPENED
    assert entry.actor == m.SYSTEM
    assert entry.at == T0
    assert entry.detail == {
        "severity": "P3", "fingerprint_rule": ["default", 1], "correlate_rule": ["node-cpu", 2]
    }


def test_open_records_rule_ids_and_versions(svc, repo):
    stored = repo.get(open_incident(svc, correlate_rule=("node-cpu", 2)).id)
    assert (stored.fingerprint_rule_id, stored.fingerprint_rule_version) == ("default", 1)
    assert (stored.correlate_rule_id, stored.correlate_rule_version) == ("node-cpu", 2)


def test_open_rejects_unknown_severity(svc):
    with pytest.raises(ValueError, match="unknown severity"):
        open_incident(svc, severity="critical")


def test_get_missing_returns_none(repo):
    assert repo.get(999) is None


def test_recurrence_points_to_original(svc, repo):
    first = open_incident(svc)
    second = open_incident(svc, recurrence_of=first.id, now=at(40))
    assert repo.get(second.id).recurrence_of == first.id
    assert repo.timeline(second.id)[0].detail["recurrence_of"] == first.id


def test_foreign_keys_are_enforced(svc):
    with pytest.raises(sqlite3.IntegrityError):
        open_incident(svc, recurrence_of=999)


# ---------- 状态转换 ----------

def test_ack_then_resolve(svc, repo):
    incident = open_incident(svc)
    acked = svc.ack(incident, actor="colin", now=at(3))
    assert (acked.status, acked.acked_at, acked.manual_lock) == ("ack", at(3), True)
    resolved = svc.resolve(acked, actor="colin", now=at(30))
    assert (resolved.status, resolved.resolved_at) == ("resolved", at(30))
    assert repo.get(incident.id) == resolved
    assert kinds(repo, incident) == [m.OPENED, m.ACKED, m.RESOLVED]
    assert [e.actor for e in repo.timeline(incident.id)] == ["system", "colin", "colin"]


def test_auto_resolve_from_open(svc, repo):
    resolved = svc.auto_resolve(open_incident(svc), now=at(10))
    assert resolved.status == "resolved"
    assert repo.timeline(resolved.id)[-1].actor == m.SYSTEM


def test_reopen_clears_resolution(svc, repo):
    incident = svc.mark_recovered(open_incident(svc), now=at(5))
    resolved = svc.auto_resolve(incident, now=at(10))
    reopened = svc.reopen(resolved, now=at(20))
    assert (reopened.status, reopened.resolved_at, reopened.recovered_at) == ("open", None, None)
    assert kinds(repo, incident)[-1] == m.REOPENED


@pytest.mark.parametrize(
    "steps, illegal",
    [
        ([], "reopen"),  # open -> open
        (["ack"], "ack"),  # ack -> ack
        (["ack"], "reopen"),  # ack -> open
        (["resolve"], "ack"),  # resolved -> ack
        (["resolve"], "resolve"),  # resolved -> resolved
    ],
)
def test_illegal_transitions_raise_and_change_nothing(svc, repo, steps, illegal):
    incident = open_incident(svc)
    actions = {
        "ack": lambda i: svc.ack(i, actor="colin", now=at(1)),
        "resolve": lambda i: svc.resolve(i, actor="colin", now=at(2)),
        "reopen": lambda i: svc.manual_reopen(i, actor="colin", now=at(3)),
    }
    for step in steps:
        incident = actions[step](incident)
    before = (repo.get(incident.id), repo.timeline(incident.id))
    with pytest.raises(InvalidTransition):
        actions[illegal](incident)
    assert (repo.get(incident.id), repo.timeline(incident.id)) == before


# ---------- manual_lock ----------

def test_acked_incident_cannot_be_auto_resolved(svc, repo):
    acked = svc.ack(open_incident(svc), actor="colin", now=at(1))
    with pytest.raises(IncidentLocked):
        svc.auto_resolve(acked, now=at(20))
    assert repo.get(acked.id).status == "ack"


def test_locked_resolved_incident_cannot_be_auto_reopened(svc):
    resolved = svc.resolve(svc.ack(open_incident(svc), actor="colin", now=at(1)), actor="colin", now=at(9))
    with pytest.raises(IncidentLocked):
        svc.reopen(resolved, now=at(15))


def test_locked_incident_still_accepts_alerts_escalation_and_marks(svc, repo):
    acked = svc.ack(open_incident(svc), actor="colin", now=at(1))
    svc.attach_alerts(acked, count=20, members=12, now=at(2))
    escalated = svc.escalate(acked, "P2", reason="12 members", now=at(2))
    recovered = svc.mark_recovered(escalated, now=at(10))
    flapping = svc.set_flapping(recovered, True, now=at(11))
    stored = repo.get(acked.id)
    assert stored == flapping
    assert (stored.status, stored.severity, stored.manual_lock) == ("ack", "P2", True)


def test_manual_reopen_sets_lock(svc, repo):
    resolved = svc.auto_resolve(open_incident(svc), now=at(10))
    reopened = svc.manual_reopen(resolved, actor="colin", now=at(50))
    assert (reopened.status, reopened.manual_lock) == ("open", True)
    assert repo.timeline(resolved.id)[-1].kind == m.MANUAL_REOPEN
    with pytest.raises(IncidentLocked):
        svc.auto_resolve(reopened, now=at(60))


# ---------- 严重度 ----------

def test_escalate_raises_severity_and_records_reason(svc, repo):
    incident = open_incident(svc, severity="P4")
    escalated = svc.escalate(incident, "P3", reason="10 members", now=at(1))
    assert escalated.severity == "P3"
    entry = repo.timeline(incident.id)[-1]
    assert entry.kind == m.ESCALATED
    assert entry.detail == {"from": "P4", "to": "P3", "reason": "10 members"}


@pytest.mark.parametrize("severity", ["P3", "P4"])
def test_escalate_never_lowers_and_same_level_is_silent(svc, repo, severity):
    incident = open_incident(svc, severity="P3")
    assert svc.escalate(incident, severity, reason="x", now=at(1)) == incident
    assert kinds(repo, incident) == [m.OPENED]


def test_escalate_rejects_unknown_severity(svc):
    with pytest.raises(ValueError):
        svc.escalate(open_incident(svc), "sev0", reason="x", now=at(1))


# ---------- 恢复标记与 flapping ----------

def test_recovered_mark_and_clear(svc, repo):
    incident = open_incident(svc)
    recovered = svc.mark_recovered(incident, now=at(5))
    assert recovered.recovered_at == at(5)
    assert svc.mark_recovered(recovered, now=at(6)) == recovered  # 已经在计时，不重置
    cleared = svc.clear_recovered(recovered, now=at(7))
    assert cleared.recovered_at is None
    assert svc.clear_recovered(cleared, now=at(8)) == cleared
    assert kinds(repo, incident) == [m.OPENED, m.RECOVERED, m.RECOVERY_CLEARED]


def test_flapping_mark_and_clear_only_record_changes(svc, repo):
    incident = open_incident(svc)
    marked = svc.set_flapping(incident, True, now=at(1))
    assert svc.set_flapping(marked, True, now=at(2)) == marked
    svc.set_flapping(marked, False, now=at(3))
    assert kinds(repo, incident) == [m.OPENED, m.FLAPPING_MARKED, m.FLAPPING_CLEARED]


# ---------- 时间线 ----------

def test_attach_alerts_writes_one_entry_per_batch(svc, repo):
    incident = open_incident(svc)
    svc.attach_alerts(incident, count=5000, members=500, now=at(1))
    entry = repo.timeline(incident.id)[-1]
    assert (entry.kind, entry.detail) == (m.ALERTS_ATTACHED, {"count": 5000, "members": 500})


def test_timeline_keeps_insertion_order_for_same_timestamp(svc, repo):
    incident = open_incident(svc)
    svc.attach_alerts(incident, count=1, members=1, now=T0)
    svc.escalate(incident, "P2", reason="x", now=T0)
    assert kinds(repo, incident) == [m.OPENED, m.ALERTS_ATTACHED, m.ESCALATED]


def test_timelines_are_separate_per_incident(svc, repo):
    a = open_incident(svc)
    b = open_incident(svc, fingerprint="fp-other")
    svc.attach_alerts(a, count=3, members=1, now=at(1))
    assert kinds(repo, a) == [m.OPENED, m.ALERTS_ATTACHED]
    assert kinds(repo, b) == [m.OPENED]


def test_state_and_timeline_are_one_transaction(svc, repo, monkeypatch):
    incident = open_incident(svc)

    def broken_insert(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(repo, "_insert_entry", broken_insert)
    with pytest.raises(sqlite3.OperationalError):
        svc.ack(incident, actor="colin", now=at(1))
    monkeypatch.undo()
    assert repo.get(incident.id).status == "open"  # UPDATE 已回滚
    assert kinds(repo, incident) == [m.OPENED]


def test_failed_create_leaves_no_incident(svc, repo, conn, monkeypatch):
    def broken_insert(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(repo, "_insert_entry", broken_insert)
    with pytest.raises(sqlite3.OperationalError):
        open_incident(svc)
    assert conn.execute("SELECT COUNT(*) FROM incidents").fetchone()[0] == 0


# ---------- 按指纹查找：归入 / 重开 / 复发 / 新建 ----------

WINDOW = timedelta(minutes=30)


def resolved_incident(svc, *, locked, at_minute=10, **overrides):
    incident = open_incident(svc, **overrides)
    if locked:
        incident = svc.ack(incident, actor="colin", now=at(1))
        return svc.resolve(incident, actor="colin", now=at(at_minute))
    return svc.auto_resolve(incident, now=at(at_minute))


def match(svc, now, fingerprint="fp-checkout-latency"):
    return svc.match_fingerprint(fingerprint, now=now, reopen_window=WINDOW)


def test_unknown_fingerprint_is_new(svc):
    assert match(svc, T0) == m.FingerprintMatch(m.NEW)


@pytest.mark.parametrize("ack", [False, True])
def test_open_or_acked_incident_is_active(svc, ack):
    incident = open_incident(svc)
    if ack:
        incident = svc.ack(incident, actor="colin", now=at(1))
    assert match(svc, at(5)) == m.FingerprintMatch(m.ACTIVE, incident)


def test_unlocked_resolved_within_window_is_reopen(svc):
    incident = resolved_incident(svc, locked=False)
    assert match(svc, at(10 + 29)) == m.FingerprintMatch(m.REOPEN, incident)


def test_locked_resolved_within_window_is_recurrence(svc):
    incident = resolved_incident(svc, locked=True)
    assert match(svc, at(10 + 29)) == m.FingerprintMatch(m.RECURRENCE, incident)


@pytest.mark.parametrize("locked", [False, True])
def test_window_boundary_is_inclusive(svc, locked):
    incident = resolved_incident(svc, locked=locked)
    exactly = at(10) + WINDOW
    assert match(svc, exactly).incident == incident
    assert match(svc, exactly + timedelta(microseconds=1)) == m.FingerprintMatch(m.NEW)


def test_default_window_is_30_minutes(svc):
    incident = resolved_incident(svc, locked=False)
    assert svc.match_fingerprint(incident.fingerprint, now=at(40)).kind == m.REOPEN
    assert svc.match_fingerprint(incident.fingerprint, now=at(41)).kind == m.NEW


def test_other_fingerprints_do_not_match(svc):
    open_incident(svc)
    assert match(svc, at(1), fingerprint="fp-other") == m.FingerprintMatch(m.NEW)


def test_unresolved_incident_wins_over_newer_resolved_one(svc, repo):
    # 例如拆分后：旧事件仍 open，新事件已关闭；新告警应归入仍未关闭的那个
    still_open = open_incident(svc)
    resolved_incident(svc, locked=False)
    assert match(svc, at(15)) == m.FingerprintMatch(m.ACTIVE, repo.get(still_open.id))


def test_several_unresolved_incidents_default_to_the_oldest_and_list_all(svc):
    # 拆分后同一指纹有两个未关闭的事件：默认归原事件（最早的），全部列出交给 correlate 按成员选
    original = open_incident(svc)
    split_off = open_incident(svc, now=at(5))
    found = match(svc, at(6))
    assert (found.kind, found.incident, found.candidates) == (m.ACTIVE, original, (original, split_off))


def test_one_unresolved_incident_has_no_candidates(svc):
    open_incident(svc)
    assert match(svc, at(1)).candidates == ()


def test_latest_resolved_incident_is_used(svc):
    resolved_incident(svc, locked=False, at_minute=5)
    newer = resolved_incident(svc, locked=True, at_minute=20)
    assert match(svc, at(25)) == m.FingerprintMatch(m.RECURRENCE, newer)


# ---------- 复发：两边互相注明 ----------

def test_recurrence_is_linked_on_both_timelines(svc, repo):
    original = resolved_incident(svc, locked=True)
    found = match(svc, at(20))
    assert found.kind == m.RECURRENCE
    new = open_incident(svc, recurrence_of=found.incident.id, now=at(20))

    assert repo.timeline(new.id)[0].detail["recurrence_of"] == original.id
    last = repo.timeline(original.id)[-1]
    assert (last.kind, last.at, last.detail) == (m.RECURRED_AS, at(20), {"incident": new.id})
    # 原事件状态不变，仍然是人工关闭的
    assert repo.get(original.id).status == "resolved"
    # 新事件开出后，它成为这个指纹的当前事件
    assert match(svc, at(21)) == m.FingerprintMatch(m.ACTIVE, new)


def test_failed_recurrence_link_writes_neither_side(svc, repo, conn, monkeypatch):
    original = resolved_incident(svc, locked=True)
    calls = []
    real_insert = repo._insert_entry

    def fail_on_second(incident_id, entry):
        calls.append(incident_id)
        if len(calls) == 2:  # 第二次写入（原事件的"复发为"）时失败
            raise sqlite3.OperationalError("disk I/O error")
        real_insert(incident_id, entry)

    monkeypatch.setattr(repo, "_insert_entry", fail_on_second)
    with pytest.raises(sqlite3.OperationalError):
        open_incident(svc, recurrence_of=original.id, now=at(20))
    monkeypatch.undo()
    assert conn.execute("SELECT COUNT(*) FROM incidents").fetchone()[0] == 1
    assert kinds(repo, original)[-1] == m.RESOLVED


# ---------- 待人工确认关闭 ----------

def acked_and_recovered(svc, recovered_minute=10):
    acked = svc.ack(open_incident(svc), actor="colin", now=at(1))
    return svc.mark_recovered(acked, now=at(recovered_minute))


def test_reminder_is_written_once_per_recovery(svc, repo):
    incident = acked_and_recovered(svc)
    assert svc.await_manual_resolve(incident, now=at(15)) is True
    assert svc.await_manual_resolve(incident, now=at(16)) is False
    assert kinds(repo, incident).count(m.AWAITING_MANUAL_RESOLVE) == 1
    assert repo.get(incident.id).status == "ack"  # 只提醒，不关闭


def test_reminder_repeats_after_a_new_recovery(svc, repo):
    incident = acked_and_recovered(svc)
    svc.await_manual_resolve(incident, now=at(15))
    incident = svc.clear_recovered(incident, now=at(20))  # 又 firing 了
    incident = svc.mark_recovered(incident, now=at(25))  # 再次恢复
    assert svc.await_manual_resolve(incident, now=at(30)) is True
    assert kinds(repo, incident).count(m.AWAITING_MANUAL_RESOLVE) == 2


def test_manually_reopened_incident_also_awaits_manual_resolve(svc):
    resolved = svc.auto_resolve(open_incident(svc), now=at(5))
    reopened = svc.manual_reopen(resolved, actor="colin", now=at(10))
    recovered = svc.mark_recovered(reopened, now=at(20))
    assert svc.await_manual_resolve(recovered, now=at(25)) is True


def test_human_can_resolve_after_reminder(svc, repo):
    incident = acked_and_recovered(svc)
    svc.await_manual_resolve(incident, now=at(15))
    resolved = svc.resolve(incident, actor="colin", now=at(40))
    assert resolved.status == "resolved"
    assert kinds(repo, incident)[-2:] == [m.AWAITING_MANUAL_RESOLVE, m.RESOLVED]


@pytest.mark.parametrize("case", ["unlocked", "not_recovered", "resolved"])
def test_reminder_only_for_locked_unresolved_recovered(svc, case):
    if case == "unlocked":
        incident = svc.mark_recovered(open_incident(svc), now=at(5))
    elif case == "not_recovered":
        incident = svc.ack(open_incident(svc), actor="colin", now=at(1))
    else:
        incident = svc.resolve(acked_and_recovered(svc), actor="colin", now=at(20))
    with pytest.raises(ValueError, match="awaits manual resolve"):
        svc.await_manual_resolve(incident, now=at(30))


# ---------- 严重度规范化 ----------

@pytest.mark.parametrize(("raw", "expected"), [
    ("P1", "P1"), ("p2", "P2"), (" P4 ", "P4"),
    ("critical", "P1"), ("HIGH", "P2"), ("warning", "P3"), ("info", "P4"),
    ("page", "P1"), ("Ticket", "P3"),  # 上游燃烧率告警的两个级别
])
def test_normalize_severity_recognized(raw, expected):
    assert m.normalize_severity(raw) == (expected, True)


@pytest.mark.parametrize("raw", [None, "", "urgent", "error", "P5", "P0", "none"])
def test_normalize_severity_unknown_defaults_to_p3(raw):
    assert m.normalize_severity(raw) == ("P3", False)


def test_severity_order_p1_is_highest():
    assert m.SEVERITY_ORDER[-1] == "P1"
    assert m.normalize_severity("critical")[0] == m.SEVERITY_ORDER[-1]
