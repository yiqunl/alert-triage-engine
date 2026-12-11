"""关联引擎：合并队列、drain、8a 一级关联、8b 聚合、resolved 的归属、乱序、8c 静默期、崩溃恢复、守恒。

告警走真实的落库和指纹计算（默认规则文件），时钟用 FakeClock 显式推进，不 sleep。
"""

import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from alert_triage.clock import FakeClock
from alert_triage.correlate import engine as e
from alert_triage.correlate.engine import CorrelationEngine
from alert_triage.correlate.dependencies import load_graph, parse_graph
from alert_triage.correlate.rules import load_rules as load_correlate_rules
from alert_triage.correlate.rules import parse_rules as parse_correlate_rules
from alert_triage.fingerprint.compute import fingerprint
from alert_triage.fingerprint.rules import load_rules as load_fingerprint_rules
from alert_triage.incidents import model as m
from alert_triage.incidents.service import IncidentService
from alert_triage.ingest.model import Alert
from alert_triage.ingest.quality import label_hash
from alert_triage.storage.alerts import CONSERVATION_PARTS, AlertRepository
from alert_triage.storage.incidents import IncidentRepository
from alert_triage.storage.sqlite import connect

RULES_DIR = Path(__file__).parents[2] / "rules"
FINGERPRINT_RULES = load_fingerprint_rules(RULES_DIR / "fingerprint.toml")
T0 = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)


# ---------- 夹具与工具 ----------

@pytest.fixture
def db(tmp_path):
    return str(tmp_path / "engine.db")


@pytest.fixture
def conn(db):
    c = connect(db)
    yield c
    c.close()


@pytest.fixture
def clock():
    return FakeClock(T0)


def rulebooks(correlate_rules=None, graph=None):
    return {
        "correlate": SimpleNamespace(rules=correlate_rules or load_correlate_rules(RULES_DIR / "correlate.toml")),
        "dependencies": SimpleNamespace(graph=graph or load_graph(RULES_DIR / "dependencies.toml")),
    }


@pytest.fixture
def engine(conn, clock):
    return CorrelationEngine(conn, rulebooks(), clock)


def make_alert(clock, *, pod="p1", status="firing", severity="P2", service="checkout-api",
               alertname="HighLatency", starts_at=None, ends_at=None, **extra_labels) -> Alert:
    labels = {"service": service, "alertname": alertname, "pod": pod, **extra_labels}
    if severity is not None:
        labels["severity"] = severity
    starts_at = starts_at or clock.now() - timedelta(minutes=1)
    if status == "resolved" and ends_at is None:
        ends_at = clock.now()
    return Alert(
        status=status, labels=labels, annotations={}, starts_at=starts_at, ends_at=ends_at,
        source="prom", label_hash=label_hash(labels), received_at=clock.now(),
    )


def ingest(conn, engine, *alerts):
    """模拟接入：一个请求落库，再把接收的告警提交给引擎。"""
    pairs = [(a, fingerprint(a, FINGERPRINT_RULES)) for a in alerts]
    outcomes = AlertRepository(conn).save_batch("prom", pairs)
    for (_, fp), outcome in zip(pairs, outcomes):
        if outcome == "accepted":
            engine.submit(fp.fingerprint)
    return pairs


def rows(conn):
    return conn.execute(
        "SELECT json_extract(labels, '$.pod') AS pod, status, outcome, incident_id, suppress_reason"
        " FROM alerts ORDER BY id"
    ).fetchall()


def incidents(conn):
    return conn.execute("SELECT id, status, severity, fingerprint FROM incidents ORDER BY id").fetchall()


def timeline(conn, incident_id):
    return [(entry.kind, entry.detail) for entry in IncidentRepository(conn).timeline(incident_id)]


def assert_conserved(conn):
    c = AlertRepository(conn).conservation()
    assert c["received"] == sum(c[part] for part in CONSERVATION_PARTS), c
    return c


# ---------- 队列与 drain ----------

def test_drain_on_empty_queue_does_nothing(engine, conn):
    assert engine.drain() == 0
    assert incidents(conn) == []


def test_storm_on_one_fingerprint_is_one_queue_entry_and_one_incident(engine, conn, clock):
    storm = [make_alert(clock, pod=f"pod-{i}") for i in range(1000)]
    ingest(conn, engine, *storm)
    assert engine.queue_depth == 1  # 1000 条告警，按指纹合并成 1 项

    assert engine.drain() == 1
    assert len(incidents(conn)) == 1
    assert {r["outcome"] for r in rows(conn)} == {"attached"}
    # 批量归入只记一条时间线
    assert timeline(conn, 1) == [
        (m.OPENED, {"severity": "P2", "fingerprint_rule": ["default", 3], "correlate_rule": ["default", 4]}),
        (m.ALERTS_ATTACHED, {"count": 1000, "members": 1000}),
    ]
    assert assert_conserved(conn)["pending"] == 0


def test_drain_budget_processes_fingerprints_first_in_first_out(engine, conn, clock):
    ingest(conn, engine, make_alert(clock, alertname="A"))
    ingest(conn, engine, make_alert(clock, alertname="B"))
    ingest(conn, engine, make_alert(clock, alertname="A", pod="p2"))  # 合并进已在队列里的 A
    assert engine.queue_depth == 2

    assert engine.drain(max_fingerprints=1) == 1
    names = conn.execute("SELECT alertname FROM incidents").fetchall()
    assert [n["alertname"] for n in names] == ["A"]
    assert engine.queue_depth == 1
    # 中途：B 还在队列里，守恒照样成立
    assert assert_conserved(conn)["pending"] == 1

    engine.drain()
    assert assert_conserved(conn)["pending"] == 0


def test_alerts_arriving_while_queued_are_processed_in_the_same_pass(engine, conn, clock):
    """入队后、处理前又来了同指纹的告警：处理时以库里的待定告警为准，一次处理完。"""
    ingest(conn, engine, make_alert(clock, pod="p1"))
    ingest(conn, engine, make_alert(clock, pod="p2"))
    engine.drain()
    assert len(incidents(conn)) == 1
    assert [r["outcome"] for r in rows(conn)] == ["attached", "attached"]


# ---------- 8a：第一条 firing 立即开事件 ----------

def test_single_firing_opens_an_incident_immediately(engine, conn, clock):
    ingest(conn, engine, make_alert(clock, severity="critical"))
    engine.drain()
    (incident,) = incidents(conn)
    assert (incident["status"], incident["severity"]) == ("open", "P1")
    assert rows(conn)[0]["incident_id"] == incident["id"]


@pytest.mark.parametrize(("raw", "recorded"), [("urgent", "urgent"), (None, e.MISSING)])
def test_unknown_or_missing_severity_opens_as_p3_and_notes_the_raw_value(engine, conn, clock, raw, recorded):
    ingest(conn, engine, make_alert(clock, severity=raw))
    engine.drain()
    assert incidents(conn)[0]["severity"] == "P3"
    opened = timeline(conn, 1)[0][1]
    assert opened["raw_severity"] == recorded


def test_more_severe_alert_escalates_the_incident(engine, conn, clock):
    """默认指纹规则不含 severity：同一告警的不同级别进同一个事件，更严重的让事件升级。"""
    ingest(conn, engine, make_alert(clock, pod="p1", severity="P3"))
    engine.drain()
    ingest(conn, engine, make_alert(clock, pod="p2", severity="P1"), make_alert(clock, pod="p3", severity="P4"))
    engine.drain()
    assert incidents(conn)[0]["severity"] == "P1"
    kinds = [kind for kind, _ in timeline(conn, 1)]
    assert kinds == [m.OPENED, m.ALERTS_ATTACHED, m.ESCALATED, m.ALERTS_ATTACHED]


def test_different_fingerprints_open_separate_incidents(engine, conn, clock):
    ingest(conn, engine, make_alert(clock, alertname="HighLatency"), make_alert(clock, alertname="HighErrorRate"))
    engine.drain()
    assert len(incidents(conn)) == 2


def test_alert_that_started_long_ago_is_correlated_normally(engine, conn, clock):
    """告警是状态：startsAt 一天前很正常（长时间故障、重启后首次收到），照常开事件。"""
    ingest(conn, engine, make_alert(clock, starts_at=T0 - timedelta(days=1)))
    engine.drain()
    assert incidents(conn)[0]["status"] == "open"


def test_locked_active_incident_still_receives_alerts(engine, conn, clock):
    ingest(conn, engine, make_alert(clock, pod="p1"))
    engine.drain()
    svc = IncidentService(IncidentRepository(conn))
    svc.ack(svc.get(1), actor="colin", now=clock.now())
    ingest(conn, engine, make_alert(clock, pod="p2"))
    engine.drain()
    assert [r["incident_id"] for r in rows(conn)] == [1, 1]
    assert incidents(conn)[0]["status"] == "ack"


# ---------- 重开窗口：重开 / 复发 / 新建 ----------

def resolve_incident(conn, clock, *, manual=False):
    svc = IncidentService(IncidentRepository(conn))
    incident = svc.get(1)
    if manual:
        svc.resolve(svc.ack(incident, actor="colin", now=clock.now()), actor="colin", now=clock.now())
    else:
        svc.auto_resolve(incident, now=clock.now())


def test_firing_within_reopen_window_reopens_the_incident(engine, conn, clock):
    ingest(conn, engine, make_alert(clock))
    engine.drain()
    resolve_incident(conn, clock)
    clock.advance(30 * 60)  # 恰好在 30 分钟窗口的边界上
    ingest(conn, engine, make_alert(clock, starts_at=clock.now()))
    engine.drain()
    assert [(i["id"], i["status"]) for i in incidents(conn)] == [(1, "open")]
    assert m.REOPENED in [kind for kind, _ in timeline(conn, 1)]


def test_firing_after_reopen_window_opens_a_new_incident(engine, conn, clock):
    ingest(conn, engine, make_alert(clock))
    engine.drain()
    resolve_incident(conn, clock)
    clock.advance(30 * 60 + 1)  # 刚过窗口
    ingest(conn, engine, make_alert(clock, starts_at=clock.now()))
    engine.drain()
    assert [(i["id"], i["status"]) for i in incidents(conn)] == [(1, "resolved"), (2, "open")]


def test_reopen_window_comes_from_correlate_rules(conn, clock):
    rules = parse_correlate_rules({"rules": [
        {"id": "default", "version": 1, "priority": 0, "scope": {"global": True}, "reopen_window_minutes": 30,
         "quiet_minutes": 5, "min_members": 0, "hold_minutes": 30, "escalate": [],
         "flap_window_minutes": 30, "flap_threshold": 3, "flap_expire_minutes": 60},
        {"id": "checkout", "version": 3, "priority": 10, "scope": {"service": "checkout-api"},
         "reopen_window_minutes": 120},
    ]})
    engine = CorrelationEngine(conn, rulebooks(rules), clock)
    ingest(conn, engine, make_alert(clock))
    engine.drain()
    resolve_incident(conn, clock)
    clock.advance(90 * 60)
    ingest(conn, engine, make_alert(clock, starts_at=clock.now()))
    engine.drain()
    assert [i["id"] for i in incidents(conn)] == [1]  # 120 分钟窗口内：重开
    row = conn.execute("SELECT correlate_rule_id, correlate_rule_version FROM incidents").fetchone()
    assert tuple(row) == ("checkout", 3)


def test_recurrence_of_manually_resolved_incident_opens_a_linked_new_incident(engine, conn, clock):
    ingest(conn, engine, make_alert(clock))
    engine.drain()
    resolve_incident(conn, clock, manual=True)
    clock.advance(10 * 60)
    ingest(conn, engine, make_alert(clock, starts_at=clock.now()))
    engine.drain()
    assert [(i["id"], i["status"]) for i in incidents(conn)] == [(1, "resolved"), (2, "open")]
    assert timeline(conn, 2)[0][1]["recurrence_of"] == 1
    assert (m.RECURRED_AS, {"incident": 2}) in timeline(conn, 1)


# ---------- resolved 的归属与乱序 ----------

def test_resolved_follows_its_firing_into_the_incident(engine, conn, clock):
    firing = make_alert(clock)
    ingest(conn, engine, firing)
    engine.drain()
    clock.advance(60)
    ingest(conn, engine, make_alert(clock, status="resolved", starts_at=firing.starts_at))
    engine.drain()
    assert [(r["status"], r["outcome"], r["incident_id"]) for r in rows(conn)] == [
        ("firing", "attached", 1), ("resolved", "attached", 1),
    ]


def test_resolved_attaches_even_when_the_incident_is_already_closed(engine, conn, clock):
    """Alertmanager 恢复后还会补发几次 resolved：照样归入原事件，不改事件状态。"""
    firing = make_alert(clock)
    ingest(conn, engine, firing)
    engine.drain()
    resolve_incident(conn, clock)
    ingest(conn, engine, make_alert(clock, status="resolved", starts_at=firing.starts_at))
    engine.drain()
    assert rows(conn)[1]["incident_id"] == 1
    assert incidents(conn)[0]["status"] == "resolved"


def test_firing_and_its_resolved_in_one_batch(engine, conn, clock):
    firing = make_alert(clock)
    ingest(conn, engine, firing, make_alert(clock, status="resolved", starts_at=firing.starts_at))
    engine.drain()
    assert [r["outcome"] for r in rows(conn)] == ["attached", "attached"]


def test_resolved_without_any_firing_is_suppressed_with_reason(engine, conn, clock):
    ingest(conn, engine, make_alert(clock, status="resolved"))
    engine.drain()
    assert incidents(conn) == []
    assert rows(conn)[0]["suppress_reason"] == e.RESOLVED_WITHOUT_INCIDENT
    assert AlertRepository(conn).suppressed_by_reason() == {e.RESOLVED_WITHOUT_INCIDENT: 1}
    assert assert_conserved(conn)["suppressed"] == 1


def test_resolved_before_firing_suppresses_the_stale_firing(engine, conn, clock):
    """乱序（方案 2）：同一次故障的 resolved 先到，之后到的 firing 已过时，不开事件。"""
    starts = clock.now() - timedelta(minutes=5)
    ingest(conn, engine, make_alert(clock, status="resolved", starts_at=starts))
    clock.advance(10)
    ingest(conn, engine, make_alert(clock, starts_at=starts))
    engine.drain()
    assert incidents(conn) == []
    assert [r["suppress_reason"] for r in rows(conn)] == [e.RESOLVED_WITHOUT_INCIDENT, e.ALREADY_RESOLVED]
    assert assert_conserved(conn)["suppressed"] == 2


def test_resolved_before_firing_across_separate_drains(engine, conn, clock):
    starts = clock.now() - timedelta(minutes=5)
    ingest(conn, engine, make_alert(clock, status="resolved", starts_at=starts))
    engine.drain()
    ingest(conn, engine, make_alert(clock, starts_at=starts))
    engine.drain()
    assert incidents(conn) == []


def test_new_occurrence_after_an_earlier_resolved_opens_an_incident(engine, conn, clock):
    """上一次故障的 resolved 不影响下一次：firing 的开始晚于 resolved 的结束，就是新的故障。"""
    ingest(conn, engine, make_alert(clock, status="resolved", starts_at=T0 - timedelta(minutes=5), ends_at=T0))
    clock.advance(60)
    ingest(conn, engine, make_alert(clock, starts_at=T0 + timedelta(seconds=30)))
    engine.drain()
    assert len(incidents(conn)) == 1
    assert [r["outcome"] for r in rows(conn)] == ["suppressed", "attached"]


def test_resolved_of_another_member_does_not_suppress_this_firing(engine, conn, clock):
    """同一指纹、不同成员（pod）：p1 的 resolved 不能让 p2 的 firing 被当成过时。"""
    starts = clock.now() - timedelta(minutes=5)
    ingest(conn, engine, make_alert(clock, pod="p1", status="resolved", starts_at=starts))
    ingest(conn, engine, make_alert(clock, pod="p2", starts_at=starts))
    engine.drain()
    assert len(incidents(conn)) == 1


def test_resolved_without_ends_at_uses_its_starts_at(engine, conn, clock):
    starts = clock.now() - timedelta(minutes=5)
    stale = make_alert(clock, status="resolved", starts_at=starts)
    ingest(conn, engine, replace(stale, ends_at=None))
    ingest(conn, engine, make_alert(clock, starts_at=starts))
    engine.drain()
    assert rows(conn)[1]["suppress_reason"] == e.ALREADY_RESOLVED


# ---------- 崩溃恢复 ----------

def run_scenario(conn, engine, clock):
    ingest(conn, engine, *[make_alert(clock, pod=f"p{i}") for i in range(5)])
    ingest(conn, engine, make_alert(clock, alertname="Other"))
    ingest(conn, engine, make_alert(clock, status="resolved", alertname="Orphan"))


def snapshot(conn):
    return ([tuple(r) for r in rows(conn)], [tuple(i) for i in incidents(conn)])


def test_crash_after_submit_before_drain_recovers_to_the_same_result(tmp_path, clock):
    # 没崩溃的一次
    normal = connect(str(tmp_path / "normal.db"))
    engine = CorrelationEngine(normal, rulebooks(), clock)
    run_scenario(normal, engine, clock)
    engine.drain()
    expected = snapshot(normal)

    # 崩溃：落库并 submit 之后、drain 之前丢掉引擎（内存队列丢失），用同一个库重启
    path = str(tmp_path / "crash.db")
    crashed = connect(path)
    run_scenario(crashed, CorrelationEngine(crashed, rulebooks(), clock), clock)
    crashed.close()

    restarted = connect(path)
    engine = CorrelationEngine(restarted, rulebooks(), clock)
    assert engine.recover() == 3
    engine.drain()
    assert snapshot(restarted) == expected
    assert assert_conserved(restarted)["pending"] == 0
    normal.close()
    restarted.close()


def test_failure_mid_fingerprint_writes_nothing_and_recovery_redoes_it(engine, conn, clock, db, monkeypatch):
    ingest(conn, engine, make_alert(clock, pod="p1"), make_alert(clock, pod="p2"))
    real_attach = AlertRepository.attach
    calls = {"n": 0}

    def flaky_attach(self, alert_id, incident_id):
        calls["n"] += 1
        if calls["n"] == 2:  # 第一条已归入、事件已开，第二条时出错
            raise sqlite3.OperationalError("disk I/O error")
        return real_attach(self, alert_id, incident_id)

    monkeypatch.setattr(AlertRepository, "attach", flaky_attach)
    with pytest.raises(sqlite3.OperationalError):
        engine.drain()

    # 整个指纹一个事务：事件没开，告警全部仍是待定
    other = sqlite3.connect(db)
    assert other.execute("SELECT COUNT(*) FROM incidents").fetchone()[0] == 0
    assert other.execute("SELECT COUNT(*) FROM alerts WHERE outcome IS NULL").fetchone()[0] == 2
    other.close()
    assert engine.queue_depth == 0  # 出错的指纹已出队，不会卡在队首

    monkeypatch.setattr(AlertRepository, "attach", real_attach)
    assert engine.recover() == 1
    engine.drain()
    assert len(incidents(conn)) == 1
    assert [r["outcome"] for r in rows(conn)] == ["attached", "attached"]


def test_recover_with_nothing_pending(engine):
    assert engine.recover() == 0
    assert engine.queue_depth == 0


# ---------- 守恒 ----------

def test_conservation_holds_midway_and_after_everything_is_drained(engine, conn, clock):
    run_scenario(conn, engine, clock)
    ingest(conn, engine, make_alert(clock, pod="p0"))  # 重复投递
    c = assert_conserved(conn)
    assert (c["received"], c["duplicate"], c["pending"]) == (8, 1, 7)

    engine.drain(max_fingerprints=1)
    assert_conserved(conn)

    engine.drain()
    c = assert_conserved(conn)
    assert (c["attached"], c["suppressed"], c["pending"]) == (6, 1, 0)


# ---------- "同一条告警"限定同一来源 ----------

def test_resolved_from_another_source_does_not_close_this_firing(engine, conn, clock):
    """一个来源的 firing 由它自己的 resolved 结束：别的来源的 resolved 不算"同一次故障"。"""
    starts = clock.now() - timedelta(minutes=5)
    other = replace(make_alert(clock, status="resolved", starts_at=starts), source="prom-west")
    ingest(conn, engine, other, make_alert(clock, starts_at=starts))
    engine.drain()
    assert [r["outcome"] for r in rows(conn)] == ["suppressed", "attached"]


def test_storm_drain_queries_use_the_idempotency_index(conn):
    """风暴时每条告警都要查"同一条告警"，必须走索引，否则单指纹风暴的处理会变成平方级。"""
    for sql in (
        "SELECT 1 FROM alerts WHERE source = 'a' AND label_hash = 'h' AND status = 'resolved'"
        " AND COALESCE(ends_at, starts_at) >= 't' AND id < 9",
        "SELECT incident_id FROM alerts WHERE source = 'a' AND label_hash = 'h' AND status = 'firing'"
        " AND outcome = 'attached' AND starts_at <= 't' ORDER BY id DESC LIMIT 1",
    ):
        plan = " ".join(row[-1] for row in conn.execute("EXPLAIN QUERY PLAN " + sql))
        assert "USING INDEX sqlite_autoindex_alerts_1 (source=? AND label_hash=?" in plan


# ---------- 8c：恢复确认（静默期）与 tick ----------

def fire(conn, engine, clock, pod="p1", **kw):
    alert = make_alert(clock, pod=pod, starts_at=T0, **kw)
    ingest(conn, engine, alert)
    engine.drain()
    return alert


def resolve(conn, engine, clock, pod="p1", **kw):
    ingest(conn, engine, make_alert(clock, pod=pod, status="resolved", starts_at=T0, **kw))
    engine.drain()


def incident(conn, incident_id=1):
    return IncidentService(IncidentRepository(conn)).get(incident_id)


def kinds(conn, incident_id=1):
    return [kind for kind, _ in timeline(conn, incident_id)]


def test_all_members_resolved_starts_quiet_period_and_tick_closes_after_it(engine, conn, clock):
    fire(conn, engine, clock)
    clock.advance(60)
    resolve(conn, engine, clock)
    assert incident(conn).recovered_at == clock.now()
    assert incident(conn).status == "open"  # 静默期内还不关闭

    clock.advance(5 * 60 - 1)  # 差 1 秒
    engine.tick()
    assert incident(conn).status == "open"

    clock.advance(1)  # 恰好满 5 分钟
    engine.tick()
    assert incident(conn).status == "resolved"
    assert kinds(conn)[-2:] == [m.RECOVERED, m.RESOLVED]


def test_partially_resolved_incident_is_not_recovered(engine, conn, clock):
    fire(conn, engine, clock, pod="p1")
    fire(conn, engine, clock, pod="p2")
    resolve(conn, engine, clock, pod="p1")
    assert incident(conn).recovered_at is None
    clock.advance(60 * 60)
    engine.tick()
    assert incident(conn).status == "open"


def test_member_identity_includes_source(engine, conn, clock):
    """两个来源的同名告警是两个成员：一个来源恢复了，另一个还在 firing。"""
    fire(conn, engine, clock)
    ingest(conn, engine, replace(make_alert(clock, starts_at=T0), source="prom-west"))
    engine.drain()
    resolve(conn, engine, clock)
    assert incident(conn).recovered_at is None


def test_firing_during_quiet_period_is_a_flap_and_restarts_the_quiet_period(engine, conn, clock):
    fire(conn, engine, clock)
    resolve(conn, engine, clock)
    clock.advance(4 * 60)
    # 静默期内同一成员再次 firing（新的一次：开始时间晚于上次恢复）
    ingest(conn, engine, make_alert(clock, starts_at=clock.now()))
    engine.drain()
    assert incident(conn).recovered_at is None
    assert kinds(conn)[-1] == m.RECOVERY_CLEARED  # 记一次 flap，事件保持 open

    clock.advance(2 * 60)
    engine.tick()
    assert incident(conn).status == "open"  # 原来的静默期已经作废

    ingest(conn, engine, make_alert(clock, status="resolved", starts_at=clock.now() - timedelta(minutes=2)))
    engine.drain()
    restarted = incident(conn).recovered_at
    assert restarted == clock.now()
    clock.advance(5 * 60)
    engine.tick()
    assert incident(conn).status == "resolved"


def test_flap_and_recovery_in_one_batch(engine, conn, clock):
    fire(conn, engine, clock)
    resolve(conn, engine, clock)
    clock.advance(60)
    again = make_alert(clock, starts_at=clock.now())
    ingest(conn, engine, again, make_alert(clock, status="resolved", starts_at=again.starts_at))
    engine.drain()
    assert kinds(conn)[-2:] == [m.RECOVERY_CLEARED, m.RECOVERED]
    assert incident(conn).recovered_at == clock.now()  # 静默期从现在重新计时


def test_locked_incident_is_never_auto_resolved_and_is_reminded_once(engine, conn, clock):
    fire(conn, engine, clock)
    svc = IncidentService(IncidentRepository(conn))
    svc.ack(svc.get(1), actor="colin", now=clock.now())
    resolve(conn, engine, clock)
    clock.advance(5 * 60)
    engine.tick()
    engine.tick()
    clock.advance(60 * 60)
    engine.tick()
    assert incident(conn).status == "ack"
    assert kinds(conn).count(m.AWAITING_MANUAL_RESOLVE) == 1

    # 再次 flap 后又恢复：这是一次新的恢复，再提醒一次
    ingest(conn, engine, make_alert(clock, starts_at=clock.now()))
    engine.drain()
    ingest(conn, engine, make_alert(clock, status="resolved", starts_at=clock.now()))
    engine.drain()
    clock.advance(5 * 60)
    engine.tick()
    assert kinds(conn).count(m.AWAITING_MANUAL_RESOLVE) == 2

    svc.resolve(svc.get(1), actor="colin", now=clock.now())  # 人工关闭
    assert incident(conn).status == "resolved"


def test_late_resolved_for_a_closed_incident_changes_nothing(engine, conn, clock):
    """事件关闭后，Alertmanager 又补发了一次 resolved（endsAt 不同，所以不是重复投递）：
    它照样归入原事件，但事件的状态和恢复记录都不变。"""
    fire(conn, engine, clock)
    resolve(conn, engine, clock)
    clock.advance(5 * 60)
    engine.tick()
    before = [k for k in kinds(conn) if k != m.ALERTS_ATTACHED]

    clock.advance(60)
    ingest(conn, engine, make_alert(clock, status="resolved", starts_at=T0, ends_at=clock.now()))
    engine.drain()
    assert rows(conn)[-1]["incident_id"] == 1
    assert incident(conn).status == "resolved"
    assert [k for k in kinds(conn) if k != m.ALERTS_ATTACHED] == before


def test_quiet_period_comes_from_correlate_rules(conn, clock):
    rules = parse_correlate_rules({"rules": [
        {"id": "default", "version": 2, "priority": 0, "scope": {"global": True},
         "reopen_window_minutes": 30, "quiet_minutes": 5, "min_members": 0, "hold_minutes": 30, "escalate": [],
         "flap_window_minutes": 30, "flap_threshold": 3, "flap_expire_minutes": 60},
        {"id": "checkout-slow-close", "version": 1, "priority": 10,
         "scope": {"service": "checkout-api"}, "quiet_minutes": 15},
    ]})
    engine = CorrelationEngine(conn, rulebooks(rules), clock)
    fire(conn, engine, clock)
    resolve(conn, engine, clock)
    clock.advance(10 * 60)
    engine.tick()
    assert incident(conn).status == "open"
    clock.advance(5 * 60)
    engine.tick()
    assert incident(conn).status == "resolved"


def test_tick_after_restart_closes_incidents_whose_quiet_period_expired_during_downtime(tmp_path, clock):
    path = str(tmp_path / "restart.db")
    conn = connect(path)
    engine = CorrelationEngine(conn, rulebooks(), clock)
    fire(conn, engine, clock)
    resolve(conn, engine, clock)
    conn.close()  # 停机

    clock.advance(30 * 60)  # 停机期间静默期早已过去
    conn = connect(path)
    engine = CorrelationEngine(conn, rulebooks(), clock)
    engine.recover()
    engine.tick()
    assert incident(conn).status == "resolved"
    conn.close()


def test_tick_with_nothing_recovered_does_nothing(engine, conn, clock):
    engine.tick()
    fire(conn, engine, clock)
    clock.advance(60 * 60)
    engine.tick()
    assert incident(conn).status == "open"


def test_conservation_holds_through_recovery_and_close(engine, conn, clock):
    fire(conn, engine, clock, pod="p1")
    fire(conn, engine, clock, pod="p2")
    resolve(conn, engine, clock, pod="p1")
    resolve(conn, engine, clock, pod="p2")
    clock.advance(5 * 60)
    engine.tick()
    c = assert_conserved(conn)
    assert (c["attached"], c["pending"]) == (4, 0)


# ---------- 8b：聚合阈值 ----------

NODE_CPU = {"service": "node", "alertname": "HighCPU"}


@pytest.fixture
def agg(conn, clock):
    """单节点 CPU 告警：10 个成员同时 firing 才开事件，30 个升到 P1；单个成员持续 60 分钟也开。"""
    rules = parse_correlate_rules({"rules": [
        {"id": "default", "version": 4, "priority": 0, "scope": {"global": True},
         "reopen_window_minutes": 30, "quiet_minutes": 5, "min_members": 0, "hold_minutes": 30, "escalate": [],
         "flap_window_minutes": 30, "flap_threshold": 3, "flap_expire_minutes": 60},
        {"id": "node-cpu", "version": 1, "priority": 20, "scope": {"service": "node", "alertname": "HighCPU"},
         "min_members": 10, "hold_minutes": 60, "escalate": [[10, "P2"], [30, "P1"]]},
    ]})
    return CorrelationEngine(conn, rulebooks(rules), clock)


def cpu(clock, node, status="firing", severity="P3", starts_at=T0, **kw):
    return make_alert(clock, pod=node, status=status, severity=severity, starts_at=starts_at, **NODE_CPU, **kw)


def cpu_fire(conn, engine, clock, *nodes, **kw):
    ingest(conn, engine, *(cpu(clock, n, **kw) for n in nodes))
    engine.drain()


def reasons(conn):
    return [r["suppress_reason"] for r in rows(conn) if r["outcome"] == "suppressed"]


def test_nine_members_wait_and_the_tenth_opens_an_escalated_incident(agg, conn, clock):
    cpu_fire(conn, agg, clock, *[f"n{i}" for i in range(9)])
    assert incidents(conn) == []
    assert assert_conserved(conn)["pending"] == 9  # 待定，没有消失

    cpu_fire(conn, agg, clock, "n9")
    [(incident_id, status, severity, _)] = incidents(conn)
    assert (status, severity) == ("open", "P2")  # 告警本身 P3，阶梯升到 P2
    opened = timeline(conn, incident_id)[0][1]
    assert opened["aggregation"] == {"trigger": "threshold", "members": 10}
    assert opened["correlate_rule"] == ["node-cpu", 1]
    c = assert_conserved(conn)
    assert (c["attached"], c["pending"]) == (10, 0)


def test_the_same_member_firing_again_counts_once(agg, conn, clock):
    cpu_fire(conn, agg, clock, *[f"n{i}" for i in range(9)])
    clock.advance(60)
    cpu_fire(conn, agg, clock, "n0", starts_at=clock.now())  # 同一节点的新一条 firing
    assert incidents(conn) == []


def test_member_identity_includes_source_for_aggregation(agg, conn, clock):
    cpu_fire(conn, agg, clock, *[f"n{i}" for i in range(9)])
    ingest(conn, agg, replace(cpu(clock, "n0"), source="prom-west"))
    agg.drain()
    assert len(incidents(conn)) == 1  # 另一个来源的同一节点是第 10 个成员


def test_more_members_after_opening_escalate_along_the_ladder(agg, conn, clock):
    cpu_fire(conn, agg, clock, *[f"n{i}" for i in range(10)])
    cpu_fire(conn, agg, clock, *[f"n{i}" for i in range(10, 29)])
    assert incidents(conn)[0]["severity"] == "P2"
    cpu_fire(conn, agg, clock, "n29")
    assert incidents(conn)[0]["severity"] == "P1"
    assert timeline(conn, 1)[-1] == (m.ESCALATED, {"from": "P2", "to": "P1", "reason": "30 members firing"})


def test_alert_severity_wins_when_higher_than_the_ladder(agg, conn, clock):
    cpu_fire(conn, agg, clock, *[f"n{i}" for i in range(9)])
    cpu_fire(conn, agg, clock, "n9", severity="P1")
    assert incidents(conn)[0]["severity"] == "P1"


def test_single_member_held_for_hold_minutes_opens_a_ticket_level_incident(agg, conn, clock):
    cpu_fire(conn, agg, clock, "n0")
    clock.advance(60 * 60 - 1)
    agg.tick()
    assert incidents(conn) == []

    clock.advance(1)  # 恰好满 60 分钟
    agg.tick()
    [(incident_id, _, severity, _)] = incidents(conn)
    assert severity == "P3"  # 按告警本身级别，不走阶梯
    assert timeline(conn, incident_id)[0][1]["aggregation"] == {"trigger": "hold", "members": 1}
    assert assert_conserved(conn)["pending"] == 0


def test_hold_counts_from_the_latest_firing_after_a_recovery(agg, conn, clock):
    cpu_fire(conn, agg, clock, "n0")
    clock.advance(50 * 60)
    # 同一批里先恢复、再开始新的一次 firing：hold 从新的一次算起
    ingest(conn, agg, cpu(clock, "n0", status="resolved", ends_at=clock.now() - timedelta(minutes=1)),
           cpu(clock, "n0", starts_at=clock.now()))
    agg.drain()
    # 已恢复的上一次（firing + resolved）立即抑制，只留下这一次在聚合里待定
    assert reasons(conn) == [e.AGGREGATED_RECOVERED, e.AGGREGATED_RECOVERED]
    assert [r["outcome"] for r in rows(conn)][-1] == "held"
    clock.advance(30 * 60)
    agg.tick()
    assert incidents(conn) == []
    clock.advance(30 * 60)
    agg.tick()
    assert len(incidents(conn)) == 1


def test_recovered_member_is_suppressed_and_counted(agg, conn, clock):
    cpu_fire(conn, agg, clock, "n0", "n1")
    clock.advance(5 * 60)
    ingest(conn, agg, cpu(clock, "n0", status="resolved"))
    agg.drain()
    assert reasons(conn) == [e.AGGREGATED_RECOVERED, e.AGGREGATED_RECOVERED]  # n0 的 firing 和 resolved
    assert AlertRepository(conn).suppressed_by_reason() == {e.AGGREGATED_RECOVERED: 2}
    c = assert_conserved(conn)
    assert (c["suppressed"], c["pending"]) == (2, 1)  # n1 仍待定


def test_resolved_without_any_firing_is_still_resolved_without_incident(agg, conn, clock):
    cpu_fire(conn, agg, clock, "n0", status="resolved")
    assert reasons(conn) == [e.RESOLVED_WITHOUT_INCIDENT]


def test_stale_firing_is_suppressed_before_aggregation(agg, conn, clock):
    ingest(conn, agg, cpu(clock, "n0", status="resolved"))
    ingest(conn, agg, cpu(clock, "n0"))  # 同一次故障，resolved 先到
    agg.drain()
    assert sorted(reasons(conn)) == sorted([e.RESOLVED_WITHOUT_INCIDENT, e.ALREADY_RESOLVED])
    assert assert_conserved(conn)["pending"] == 0


def test_aggregation_also_gates_reopening(agg, conn, clock):
    """事件关闭后在重开窗口内：单个成员 firing 不重开，再次达到阈值才重开原事件。"""
    nodes = [f"n{i}" for i in range(10)]
    cpu_fire(conn, agg, clock, *nodes)
    clock.advance(60)
    cpu_fire(conn, agg, clock, *nodes, status="resolved")
    clock.advance(5 * 60)
    agg.tick()
    assert incidents(conn)[0]["status"] == "resolved"

    clock.advance(60)
    cpu_fire(conn, agg, clock, "n0", starts_at=clock.now())
    assert incidents(conn)[0]["status"] == "resolved"  # 单个成员：待定，不重开
    cpu_fire(conn, agg, clock, *nodes[1:], starts_at=clock.now())
    assert [(r["id"], r["status"]) for r in incidents(conn)] == [(1, "open")]
    assert m.REOPENED in [kind for kind, _ in timeline(conn, 1)]


def test_tick_leaves_queued_fingerprints_to_drain(agg, conn, clock):
    cpu_fire(conn, agg, clock, *[f"n{i}" for i in range(9)])
    ingest(conn, agg, cpu(clock, "n9"))  # 已入队、还没 drain
    agg.tick()
    assert incidents(conn) == []
    agg.drain()
    assert len(incidents(conn)) == 1


def test_hold_expired_during_downtime_opens_after_restart(tmp_path, clock):
    path = str(tmp_path / "restart.db")
    conn = connect(path)
    rules = parse_correlate_rules({"rules": [
        {"id": "default", "version": 4, "priority": 0, "scope": {"global": True},
         "reopen_window_minutes": 30, "quiet_minutes": 5, "min_members": 3, "hold_minutes": 60, "escalate": [],
         "flap_window_minutes": 30, "flap_threshold": 3, "flap_expire_minutes": 60},
    ]})
    first = CorrelationEngine(conn, rulebooks(rules), clock)
    cpu_fire(conn, first, clock, "n0")
    conn.close()  # 停机

    clock.advance(2 * 60 * 60)
    conn = connect(path)
    engine = CorrelationEngine(conn, rulebooks(rules), clock)
    engine.recover()
    engine.drain()
    engine.tick()
    assert len(incidents(conn)) == 1
    assert assert_conserved(conn)["pending"] == 0
    conn.close()


def test_pending_is_zero_once_the_clock_passes_hold(agg, conn, clock):
    """守恒：场景结束、时钟推进过所有窗口后，待定必须为 0（根目录第 16 条）。"""
    cpu_fire(conn, agg, clock, "n0", "n1", "n2")
    clock.advance(10 * 60)
    ingest(conn, agg, cpu(clock, "n1", status="resolved"))
    agg.drain()
    assert assert_conserved(conn)["pending"] == 2
    clock.advance(60 * 60)
    agg.tick()
    c = assert_conserved(conn)
    assert (c["pending"], c["suppressed"], c["attached"]) == (0, 2, 2)


# ---------- 8d：flapping 标记 ----------
# 默认规则：同一成员 30 分钟内 firing 3 次 -> 标记；标记满 60 分钟仍在抖动 -> 提醒一次。

def flap_once(conn, engine, clock, pod="p1", up_seconds=60):
    """一次完整的抖动：新的一次 firing（开始时间是现在），up_seconds 后恢复。"""
    started = clock.now()
    ingest(conn, engine, make_alert(clock, pod=pod, starts_at=started))
    engine.drain()
    clock.advance(up_seconds)
    ingest(conn, engine, make_alert(clock, pod=pod, status="resolved", starts_at=started))
    engine.drain()


def flapping(conn, incident_id=1):
    return incident(conn, incident_id).flapping


def test_third_firing_within_the_window_marks_flapping(engine, conn, clock):
    flap_once(conn, engine, clock)
    clock.advance(60)
    flap_once(conn, engine, clock)
    clock.advance(60)
    assert not flapping(conn)
    ingest(conn, engine, make_alert(clock, starts_at=clock.now()))
    engine.drain()
    assert flapping(conn)
    marked = [d for k, d in timeline(conn, 1) if k == m.FLAPPING_MARKED]
    assert marked == [{"source": "prom", "label_hash": make_alert(clock).label_hash, "firings": 3}]


def test_firing_exactly_one_window_ago_no_longer_counts(engine, conn, clock):
    flap_once(conn, engine, clock)  # 第 1 次在 T0
    clock.advance(10 * 60 - 60)
    flap_once(conn, engine, clock)  # 第 2 次在 T0 + 10 分钟
    clock.advance(20 * 60 - 60)     # 现在恰好 T0 + 30 分钟：第 1 次已经出了窗口
    ingest(conn, engine, make_alert(clock, starts_at=clock.now()))
    engine.drain()
    assert not flapping(conn)


def test_different_members_firing_once_each_is_not_flapping(engine, conn, clock):
    for pod in ("p1", "p2", "p3", "p4"):
        fire(conn, engine, clock, pod=pod)
    assert not flapping(conn)


def test_flapping_counts_across_reopens(engine, conn, clock):
    """每次恢复后静默满 5 分钟事件就关闭，下一次 firing 重开——仍是同一个事件，计数累计。"""
    for _ in range(2):
        flap_once(conn, engine, clock)
        clock.advance(6 * 60)
        engine.tick()
        assert incident(conn).status == "resolved"
    ingest(conn, engine, make_alert(clock, starts_at=clock.now()))
    engine.drain()
    assert [r["id"] for r in incidents(conn)] == [1]
    assert incident(conn).status == "open"  # 状态照常变化，只是之后不通知
    assert flapping(conn)


def test_flapping_is_marked_once(engine, conn, clock):
    for _ in range(5):
        flap_once(conn, engine, clock)
        clock.advance(60)
    assert kinds(conn).count(m.FLAPPING_MARKED) == 1


def test_flapping_clears_only_after_a_quiet_window(engine, conn, clock):
    for _ in range(3):
        flap_once(conn, engine, clock)
        clock.advance(60)
    assert flapping(conn)
    clock.advance(20 * 60)
    engine.tick()
    assert flapping(conn)  # 窗口内仍有成员 firing 了不止 1 次

    clock.advance(10 * 60)  # 最近 30 分钟内没有任何成员 firing 超过 1 次
    engine.tick()
    assert not flapping(conn)
    assert kinds(conn)[-1] == m.FLAPPING_CLEARED


def test_steady_firing_after_flapping_clears_the_mark(engine, conn, clock):
    """不再抖动、稳定 firing：一个窗口之后取消标记，之后的变化照常通知。"""
    for _ in range(2):
        flap_once(conn, engine, clock)
        clock.advance(60)
    ingest(conn, engine, make_alert(clock, starts_at=clock.now()))  # 第 3 次，之后一直 firing
    engine.drain()
    assert flapping(conn)
    clock.advance(30 * 60)
    engine.tick()
    assert not flapping(conn)
    assert incident(conn).status == "open"


def test_persistent_flapping_is_reminded_once_per_mark(engine, conn, clock):
    def flap_for(minutes):
        for _ in range(minutes // 5):
            flap_once(conn, engine, clock, up_seconds=60)
            clock.advance(4 * 60)
            engine.tick()

    flap_for(15)
    assert flapping(conn)
    flap_for(45)  # 标记后约 50 分钟：还没到 60 分钟
    assert m.FLAPPING_PERSISTING not in kinds(conn)
    flap_for(30)  # 超过 60 分钟，仍在抖动
    reminders = [d for k, d in timeline(conn, 1) if k == m.FLAPPING_PERSISTING]
    assert len(reminders) == 1
    # 第 3 次（T0+10 分钟）标记，T0+70 分钟的 tick 提醒：标记之后的第 4–14 次，共 11 次被抑制的反复可见
    assert reminders[0]["firings"] == 11

    clock.advance(31 * 60)  # 不再抖动 -> 取消
    engine.tick()
    assert not flapping(conn)
    flap_for(15)            # 再次抖动 -> 重新标记
    flap_for(70)
    assert kinds(conn).count(m.FLAPPING_PERSISTING) == 2


def test_locked_incident_is_still_marked_flapping(engine, conn, clock):
    fire(conn, engine, clock)
    svc = IncidentService(IncidentRepository(conn))
    svc.ack(svc.get(1), actor="colin", now=clock.now())
    for _ in range(3):
        flap_once(conn, engine, clock)
        clock.advance(60)
    assert flapping(conn)
    assert incident(conn).status == "ack"


def test_flapping_detection_can_be_turned_off(conn, clock):
    rules = parse_correlate_rules({"rules": [
        {"id": "default", "version": 4, "priority": 0, "scope": {"global": True},
         "reopen_window_minutes": 30, "quiet_minutes": 5, "min_members": 0, "hold_minutes": 30, "escalate": [],
         "flap_window_minutes": 30, "flap_threshold": 0, "flap_expire_minutes": 60},
    ]})
    engine = CorrelationEngine(conn, rulebooks(rules), clock)
    for _ in range(5):
        flap_once(conn, engine, clock)
        clock.advance(60)
    assert not flapping(conn)


def test_conservation_holds_while_flapping(engine, conn, clock):
    for _ in range(4):
        flap_once(conn, engine, clock)
        clock.advance(60)
    c = assert_conserved(conn)
    assert (c["attached"], c["pending"], c["suppressed"]) == (8, 0, 0)


# ---------- 二级关联（级联） ----------
# 依赖图 gateway -> app -> db：db 挂了，app、gateway 跟着报警；根因是 db。

GRAPH = parse_graph({"version": 1, "link_window_minutes": 15, "depends_on": {"gateway": ["app"], "app": ["db"]}})


@pytest.fixture
def cascade(conn, clock):
    return CorrelationEngine(conn, rulebooks(graph=GRAPH), clock)


def open_on(conn, engine, clock, service, **kw):
    """service 上的一条新告警（开始时间是现在），返回它所在的事件 id。"""
    ingest(conn, engine, make_alert(clock, service=service, starts_at=clock.now(), **kw))
    engine.drain()
    return conn.execute("SELECT incident_id FROM alerts ORDER BY id DESC LIMIT 1").fetchone()[0]


def resolve_on(conn, engine, clock, service, starts_at):
    ingest(conn, engine, make_alert(clock, service=service, status="resolved", starts_at=starts_at))
    engine.drain()


def parent_of(conn, incident_id):
    return incident(conn, incident_id).parent_id


def test_downstream_incidents_join_the_root_cause_group(cascade, conn, clock):
    db = open_on(conn, cascade, clock, "db")
    clock.advance(60)
    app = open_on(conn, cascade, clock, "app")
    clock.advance(60)
    gateway = open_on(conn, cascade, clock, "gateway")
    assert (parent_of(conn, db), parent_of(conn, app), parent_of(conn, gateway)) == (None, db, db)
    assert timeline(conn, app)[-2][0] == m.LINKED_TO_PARENT  # 之后还有一条"归入告警"
    assert timeline(conn, app)[-2][1] == {"parent": db, "root_service": "db", "graph_version": 1}
    children = [d for k, d in timeline(conn, db) if k == m.CHILD_LINKED]
    assert children == [{"child": app, "service": "app"}, {"child": gateway, "service": "gateway"}]


def test_child_of_a_child_points_at_the_group_root(cascade, conn, clock):
    """db 已在窗口外，但它的子事件 app 在窗口内：gateway 挂到组的根 db 上，父子只有一层。"""
    db = open_on(conn, cascade, clock, "db")
    clock.advance(10 * 60)
    open_on(conn, cascade, clock, "app")
    clock.advance(10 * 60)
    gateway = open_on(conn, cascade, clock, "gateway")
    assert parent_of(conn, gateway) == db


def test_late_upstream_incident_does_not_re_root(cascade, conn, clock):
    """app 先开（组的根）、gateway 挂到 app 下；db 后开：不收编，只记疑似更上游根因。"""
    app = open_on(conn, cascade, clock, "app")
    clock.advance(60)
    gateway = open_on(conn, cascade, clock, "gateway")
    clock.advance(60)
    db = open_on(conn, cascade, clock, "db")

    assert (parent_of(conn, app), parent_of(conn, gateway), parent_of(conn, db)) == (None, app, None)
    assert (m.SUSPECTED_UPSTREAM_ROOT, {"incident": db, "service": "db"}) in timeline(conn, app)
    assert m.SUSPECTED_UPSTREAM_ROOT not in kinds(conn, gateway)  # 只记在组的根上
    assert (m.POSSIBLE_ROOT_OF, {"incidents": [app]}) in timeline(conn, db)


def test_most_upstream_candidate_wins_over_an_earlier_one(cascade, conn, clock):
    app = open_on(conn, cascade, clock, "app")
    clock.advance(60)
    db = open_on(conn, cascade, clock, "db")  # 后开，不收编 app
    clock.advance(60)
    gateway = open_on(conn, cascade, clock, "gateway")
    assert parent_of(conn, gateway) == db  # 候选 app 和 db 里取最上游的 db
    assert parent_of(conn, app) is None


@pytest.mark.parametrize(("minutes", "linked"), [(15, True), (15 + 1 / 60, False)])
def test_link_window_boundary(cascade, conn, clock, minutes, linked):
    db = open_on(conn, cascade, clock, "db")
    clock.advance(minutes * 60)
    app = open_on(conn, cascade, clock, "app")
    assert parent_of(conn, app) == (db if linked else None)


def test_resolved_upstream_incident_is_not_a_parent(cascade, conn, clock):
    db = open_on(conn, cascade, clock, "db")
    resolve_on(conn, cascade, clock, "db", starts_at=T0)
    clock.advance(5 * 60)
    cascade.tick()
    assert incident(conn, db).status == "resolved"
    app = open_on(conn, cascade, clock, "app")
    assert parent_of(conn, app) is None


def test_diamond_picks_the_earliest_of_equally_upstream_candidates(conn, clock):
    graph = parse_graph({"version": 1, "link_window_minutes": 15,
                         "depends_on": {"gateway": ["app1", "app2"], "app1": ["db"], "app2": ["db"]}})
    engine = CorrelationEngine(conn, rulebooks(graph=graph), clock)
    app2 = open_on(conn, engine, clock, "app2")
    clock.advance(60)
    open_on(conn, engine, clock, "app1")
    clock.advance(60)
    gateway = open_on(conn, engine, clock, "gateway")
    assert parent_of(conn, gateway) == app2


def test_locked_parent_still_takes_children_and_stays_acked(cascade, conn, clock):
    db = open_on(conn, cascade, clock, "db")
    svc = IncidentService(IncidentRepository(conn))
    svc.ack(svc.get(db), actor="colin", now=clock.now())
    app = open_on(conn, cascade, clock, "app")
    assert parent_of(conn, app) == db
    assert incident(conn, db).status == "ack"


def test_service_outside_the_graph_is_never_linked(cascade, conn, clock):
    open_on(conn, cascade, clock, "db")
    other = open_on(conn, cascade, clock, "billing")
    assert parent_of(conn, other) is None
    assert m.POSSIBLE_ROOT_OF not in kinds(conn, other)


def test_reopened_child_keeps_its_parent(cascade, conn, clock):
    db = open_on(conn, cascade, clock, "db")
    app = open_on(conn, cascade, clock, "app")
    resolve_on(conn, cascade, clock, "app", starts_at=clock.now())
    clock.advance(5 * 60)
    cascade.tick()
    assert incident(conn, app).status == "resolved"
    clock.advance(60)
    assert open_on(conn, cascade, clock, "app") == app  # 重开窗口内：同一个事件
    assert parent_of(conn, app) == db
    assert kinds(conn, app).count(m.LINKED_TO_PARENT) == 1


def test_parent_waits_for_its_children_before_closing(cascade, conn, clock):
    db = open_on(conn, cascade, clock, "db")
    app_started = clock.now()
    app = open_on(conn, cascade, clock, "app")
    resolve_on(conn, cascade, clock, "db", starts_at=T0)
    clock.advance(10 * 60)
    cascade.tick()
    assert incident(conn, db).status == "open"  # 静默期已满，但子事件 app 还没关闭

    resolve_on(conn, cascade, clock, "app", starts_at=app_started)
    clock.advance(5 * 60)
    cascade.tick()  # 这一次 tick 先看 db（子事件还开着），再关 app
    assert (incident(conn, app).status, incident(conn, db).status) == ("resolved", "open")
    cascade.tick()
    assert incident(conn, db).status == "resolved"


def test_conservation_holds_through_a_cascade(cascade, conn, clock):
    for service in ("db", "app", "gateway"):
        open_on(conn, cascade, clock, service)
        clock.advance(30)
    c = assert_conserved(conn)
    assert (c["attached"], c["pending"]) == (3, 0)
