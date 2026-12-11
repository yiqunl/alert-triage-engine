"""解除挂接：子事件从父事件下移出、重新独立；它的团队收到 ticket；错误码。

依赖图（rules/dependencies.toml）：gateway -> checkout-api -> orders-db。
团队（rules/teams.toml）：orders-db、checkout-api 属于 payments，gateway 属于 edge。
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
    with TestClient(create_app(db_path=str(tmp_path / "unlink.db"), clock=clock, correlate_interval=None)) as c:
        yield c


def step(client):
    client.portal.call(client.app.state.runner.step)


def send(client, service, state="triggered", at=T, priority="P2"):
    item = json.loads(FIXTURE.read_text(encoding="utf-8"))
    item.update(service=service, state=state, occurred_at=at, priority=priority, tags={"host": f"{service}-1"})
    del item["event_id"]
    client.post(URL, json=item)
    step(client)


def detail(client, incident_id):
    return client.get(f"/incidents/{incident_id}").json()


def unlink(client, incident_id, **body):
    return client.post(f"/incidents/{incident_id}/unlink", json={"actor": "colin", **body})


@pytest.fixture
def cascade(client, clock):
    send(client, "orders-db")      # INC-1：根
    clock.advance(30)
    send(client, "checkout-api")   # INC-2：按依赖图自动挂到 INC-1 下
    clock.advance(30)
    send(client, "gateway")        # INC-3：也挂到 INC-1 下
    assert [(i["id"], i["parent_id"]) for i in client.get("/incidents").json()["incidents"]] == [
        (3, 1), (2, 1), (1, None)]
    return client


def test_unlinked_child_becomes_its_own_locked_root(cascade):
    response = unlink(cascade, 2)
    assert response.status_code == 200
    body = response.json()
    assert (body["incident"]["parent_id"], body["incident"]["manual_lock"]) == (None, True)
    assert body["former_parent"]["display_id"] == "INC-1"
    assert detail(cascade, 1)["children"] == ["INC-3"]       # 只移出这一个
    assert detail(cascade, 1)["incident"]["manual_lock"] is False   # 父事件不变


def test_both_timelines_record_who_and_why(cascade):
    unlink(cascade, 2, comment="checkout-api has its own bad deploy")
    child, parent = detail(cascade, 2)["timeline"][-1], detail(cascade, 1)["timeline"][-1]
    assert (child["kind"], child["actor"], child["detail"]) == (
        "unlinked_from", "colin", {"parent": 1, "comment": "checkout-api has its own bad deploy"})
    assert (parent["kind"], parent["actor"], parent["detail"]) == (
        "child_unlinked", "colin", {"child": 2, "service": "checkout-api",
                                    "comment": "checkout-api has its own bad deploy"})


def test_its_team_gets_a_ticket_and_the_parent_is_not_notified(cascade):
    unlink(cascade, 2)
    step(cascade)
    notes = cascade.get("/notifications").json()["notifications"]
    assert notes[0]["kind"] == "unlinked_from"
    assert (notes[0]["level"], notes[0]["teams"], notes[0]["incident"]) == ("ticket", ["payments"], "INC-2")
    assert "unlinked from INC-1 by colin" in notes[0]["message"]
    assert not any(n["kind"] == "child_unlinked" for n in notes)


def test_after_unlinking_its_escalations_page_again(client, clock):
    send(client, "orders-db")                       # INC-1：根
    clock.advance(30)
    send(client, "checkout-api", priority="P4")     # INC-2：子事件，P4
    send(client, "checkout-api", priority="P3", at=T + 60)   # 挂着时升级（info -> ticket）：按子事件抑制
    unlink(client, 2)
    send(client, "checkout-api", priority="P1", at=T + 120)  # 解除后升级（ticket -> page）：照常通知
    step(client)
    escalations = [(n["outcome"], n.get("suppress_reason"), n["level"])
                   for n in reversed(client.get("/notifications").json()["notifications"])
                   if n["kind"] == "escalated" and n["incident"] == "INC-2"]
    assert escalations == [("suppressed", "child_of_parent", None), ("sent", None, "page")]


def test_engine_does_not_link_it_back(cascade):
    unlink(cascade, 2)
    send(cascade, "checkout-api", at=T + 60)      # 同一事件继续收告警
    assert detail(cascade, 2)["incident"]["parent_id"] is None


def test_the_former_parent_no_longer_waits_for_it(cascade, clock):
    unlink(cascade, 2)
    for service in ("orders-db", "gateway"):
        send(cascade, service, state="resolved", at=T + 60)
    clock.advance(301)
    step(cascade)                                  # 子事件先关
    clock.advance(1)                               # tick 每秒一次：父事件在下一次 tick 关
    step(cascade)
    assert detail(cascade, 3)["incident"]["status"] == "resolved"
    assert detail(cascade, 1)["incident"]["status"] == "resolved"
    assert detail(cascade, 2)["incident"]["status"] == "open"   # 它自己的故障还在


def test_a_manual_link_can_be_undone(client, clock):
    send(client, "checkout-api")                   # INC-1
    clock.advance(30)
    send(client, "orders-db")                      # INC-2：更上游、后到
    client.post("/incidents/1/link", json={"actor": "colin", "parent_id": 2})
    assert unlink(client, 1).status_code == 200
    assert detail(client, 1)["incident"]["parent_id"] is None
    assert "- Unlinked from INC-2 by colin" in client.get("/incidents/1/rca").text
    assert "- INC-1 (checkout-api) was unlinked from this group by colin." in client.get("/incidents/2/rca").text


def test_unlinking_a_root_is_409_and_changes_nothing(cascade):
    before = detail(cascade, 1)
    response = unlink(cascade, 1)
    assert response.status_code == 409
    assert "not linked" in response.json()["detail"]
    assert detail(cascade, 1) == before


def test_unlinking_a_resolved_child_is_409_and_changes_nothing(cascade):
    cascade.post("/incidents/2/resolve", json={"actor": "colin"})
    before = (detail(cascade, 2), detail(cascade, 1))
    assert unlink(cascade, 2).status_code == 409
    assert (detail(cascade, 2), detail(cascade, 1)) == before


def test_unknown_incident_is_404(client):
    assert unlink(client, 9).status_code == 404


@pytest.mark.parametrize("body", [{}, {"actor": ""}, {"actor": "colin", "comment": "x" * 1001}])
def test_bad_body_is_422(cascade, body):
    assert cascade.post("/incidents/2/unlink", json=body).status_code == 422
    assert detail(cascade, 2)["incident"]["parent_id"] == 1


def test_page_has_an_unlink_button(client):
    assert 'id="act-unlink"' in client.get("/demo").text
    assert "/incidents/${selected}/unlink" in client.get("/demo").text
