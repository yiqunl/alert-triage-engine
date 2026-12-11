"""场景生成器和渲染：确定性、合成数据的形状、两种接入格式。"""

import re
from datetime import datetime, timedelta, timezone

from alert_triage.generators.scenario import Step, SyntheticAlert, render_body
from alert_triage.generators.storm import storm

START = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)
IP = re.compile(r"\b\d{1,3}(\.\d{1,3}){3}\b")


def firing_alerts(scenario):
    return [a for s in scenario.steps for a in s.alerts if a.status == "firing"]


def test_storm_is_deterministic_for_a_seed():
    assert storm(seed=7) == storm(seed=7)
    assert storm(seed=7) != storm(seed=8)


def test_storm_shape():
    scenario = storm(pods=500, batch_size=100)
    pods = {a.labels["pod"] for a in firing_alerts(scenario)}
    assert len(pods) == 500
    assert all(len(step.alerts) <= 100 for step in scenario.steps)
    assert [s.at for s in scenario.steps] == sorted(s.at for s in scenario.steps)
    # 每条 firing 都在故障开始之后才发出；每个 pod 最后都恢复
    assert all(a.starts <= s.at for s in scenario.steps for a in s.alerts)
    resolved = {a.labels["pod"] for s in scenario.steps for a in s.alerts if a.status == "resolved"}
    assert resolved == pods
    assert scenario.until > scenario.steps[-1].at


def test_storm_redelivers_whole_webhooks():
    scenario = storm(redeliver=1.0)
    assert len(scenario.steps) == 2 * len(storm(redeliver=0.0).steps)


def test_storm_contains_no_ip_addresses():
    rendered = str([render_body(step, START) for step in storm().steps])
    assert not IP.search(rendered)


def alert(status="firing", ends=None):
    labels = {"alertname": "HighErrorRate", "service": "orders-db", "severity": "critical", "pod": "p1"}
    return SyntheticAlert(status, labels, timedelta(seconds=10), ends, "boom")


def test_render_alertmanager():
    step = Step(timedelta(seconds=20), "alertmanager", "prom", (alert(), alert("resolved", timedelta(seconds=15))))
    path, body = render_body(step, START)
    assert path == "/alerts/alertmanager?source=prom"
    assert body["status"] == "firing"
    first, second = body["alerts"]
    assert (first["startsAt"], first["endsAt"]) == ("2026-12-11T10:00:10Z", "0001-01-01T00:00:00Z")
    assert second["endsAt"] == "2026-12-11T10:00:15Z"


def test_render_generic_uses_start_for_firing_and_end_for_resolved():
    step = Step(timedelta(seconds=20), "generic", "legacy", (alert(), alert("resolved", timedelta(seconds=15))))
    path, body = render_body(step, START)
    assert path == "/alerts/generic?source=legacy"
    assert [(i["state"], i["occurred_at"] - int(START.timestamp())) for i in body] == [
        ("triggered", 10), ("resolved", 15)]
    assert body[0]["priority"] == "P1"
    assert body[0]["tags"] == {"pod": "p1"}
