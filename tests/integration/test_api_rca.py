"""RCA 草稿（A4）：每一节都来自已有数据；没有的数据不编；"根本原因""改进项"留给人填。

依赖图（rules/dependencies.toml）：checkout-api -> orders-db。没有团队归属的服务落到 sre。
"""

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from alert_triage.app import create_app
from alert_triage.clock import FakeClock

FIXTURE = Path(__file__).parent.parent / "fixtures" / "generic_alert.json"
URL = "/alerts/generic?source=legacy-monitor"
NOW = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)
T = int(NOW.timestamp())


@pytest.fixture
def clock():
    return FakeClock(NOW)


@pytest.fixture
def client(tmp_path, clock):
    with TestClient(create_app(db_path=str(tmp_path / "rca.db"), clock=clock, correlate_interval=None)) as c:
        yield c


def send(client, host="db-1", service="payment-db", state="triggered", at=T, priority="P2", step=True):
    item = json.loads(FIXTURE.read_text(encoding="utf-8"))
    item.update(service=service, state=state, occurred_at=at, priority=priority, tags={"host": host})
    del item["event_id"]
    client.post(URL, json=item)
    if step:
        client.portal.call(client.app.state.runner.step)


def rca(client, incident_id):
    response = client.get(f"/incidents/{incident_id}/rca")
    assert response.status_code == 200
    return response.text


def test_unknown_incident_is_404(client):
    assert client.get("/incidents/9/rca").status_code == 404


def test_open_incident_draft_has_every_section_and_leaves_the_cause_to_a_person(client, clock):
    send(client)
    clock.advance(120)
    response = client.get("/incidents/1/rca")
    assert response.headers["content-type"].startswith("text/markdown")
    text = response.text
    assert text.startswith("# RCA draft: INC-1 payment-db replication_lag_seconds")
    for section in ("## Summary", "## Impact", "## Timeline (UTC)", "## Root-cause clues", "## Noise reduction",
                    "## Notifications sent", "## Rules applied", "## Root cause", "## Action items"):
        assert section in text
    assert "- Severity: P2" in text
    assert "- Opened: 2026-12-11 10:00:00" in text
    assert "- Duration: 2m 00s so far (not resolved)" in text
    assert "Resolved:" not in text and "Acknowledged:" not in text
    assert "- No correlation clues were recorded for this incident." in text
    assert "| 2026-12-11 10:00:00 | page | sre |" in text       # P2 -> page，没有归属的服务 -> sre
    assert "- Fingerprint rule: default v" in text
    assert "TODO: what actually failed, and why." in text


def test_noise_reduction_counts_deliveries_alerts_and_members(client):
    send(client, "db-1", step=False)
    send(client, "db-1", step=False)    # 同一次投递重发：只加 delivery_count
    send(client, "db-2")
    text = rca(client, 1)
    assert "- 3 deliveries -> 2 alert(s) after de-duplication -> 2 member(s) -> 1 incident." in text
    assert "- 2 member(s) (source + label set) from 1 source(s): legacy-monitor" in text
    assert text.count("| firing | 1 |") == 2      # 成员表：每个成员一行
    assert "No notifications were suppressed." in text


def test_storm_lists_only_the_top_members(client):
    for n in range(12):
        send(client, f"db-{n:02d}", step=False)
    client.portal.call(client.app.state.runner.step)
    text = rca(client, 1)
    assert "- 12 member(s)" in text
    assert "2 more member(s) not listed." in text


def test_old_starts_at_is_shown_when_earlier_than_opening(client):
    send(client, at=T - 3600)            # 故障一小时前就开始了（根目录第 10 条）
    assert "- Earliest alert startsAt: 2026-12-11 09:00:00" in rca(client, 1)


def test_resolved_incident_has_end_duration_and_omits_noisy_entries(client, clock):
    send(client)
    clock.advance(60)
    send(client, state="resolved", at=T + 60)
    clock.advance(301)                   # 静默期 5 分钟满了，自动关闭（8c）
    client.portal.call(client.app.state.runner.step)
    text = rca(client, 1)
    assert "- Status: resolved" in text
    assert "- Resolved: 2026-12-11 10:06:01" in text
    assert "- Duration: 6m 01s\n" in text
    assert "| recovered |" not in text
    assert "Not listed: 2 alerts_attached, 1 recovered."   # firing 和 resolved 各归入一次 in text
    assert "| info | sre |" in text      # resolved 发 info 给通知过的团队


def test_manual_ack_shows_who_and_when(client, clock):
    send(client)
    clock.advance(90)
    client.post("/incidents/1/ack", json={"actor": "colin"})
    text = rca(client, 1)
    assert "- Status: ack (manual lock)" in text
    assert "- Acknowledged: 2026-12-11 10:01:30 (1m 30s after opening)" in text
    assert "| acked | colin |" in text


def test_cascade_root_lists_children_and_child_points_at_the_root(client, clock):
    send(client, "orders-db-1", service="orders-db")
    clock.advance(30)
    send(client, "checkout-1", service="checkout-api")
    root, child = rca(client, 1), rca(client, 2)
    assert "- 1 downstream incident(s) linked under this one:" in root
    assert "  - INC-2 checkout-api replication_lag_seconds P2 open" in root
    assert "- Root of a cascade group with 1 downstream incident(s)." in root
    assert ("- Linked under INC-1 (orders-db) by the dependency graph: "
            "this incident is treated as a downstream symptom.") in child
    assert "- Dependency graph: v1" in child
    assert "- Team ownership: v" in child


def test_reversed_cascade_shows_the_suspected_root_then_the_manual_link(client, clock):
    send(client, "checkout-1", service="checkout-api")   # INC-1
    clock.advance(30)
    send(client, "orders-db-1", service="orders-db")     # INC-2：更上游、后到
    assert ("- INC-2 on orders-db opened later further upstream: suspected root cause, "
            "not re-rooted automatically, needs confirmation.") in rca(client, 1)
    assert "may be the root cause of INC-1." in rca(client, 2)
    client.post("/incidents/1/link", json={"actor": "colin", "parent_id": 2})
    assert "- Linked under INC-2 (orders-db) manually by colin" in rca(client, 1)
    assert "- Root of a cascade group with 1 downstream incident(s)." in rca(client, 2)


def test_split_is_a_clue_on_both_sides(client):
    send(client, "db-1", step=False)
    send(client, "db-2")
    members = client.get("/incidents/1").json()["members"]
    client.post("/incidents/1/split", json={"actor": "colin", "members": [
        {"source": members[0]["source"], "label_hash": members[0]["label_hash"]}]})
    assert "- 1 member(s) were split out to INC-2 by colin." in rca(client, 1)
    assert "- Split out of INC-1 by colin." in rca(client, 2)


def test_draft_is_read_only(client):
    send(client)
    before = client.get("/incidents/1").json()
    rca(client, 1)
    assert client.get("/incidents/1").json() == before
