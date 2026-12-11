"""查询接口和人工操作接口（A1）：列表、详情、ack、resolve、手动重开，以及每种错误码。"""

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


@pytest.fixture
def item():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


@pytest.fixture
def clock():
    return FakeClock(NOW)


@pytest.fixture
def client(tmp_path, clock):
    with TestClient(create_app(db_path=str(tmp_path / "api.db"), clock=clock, correlate_interval=None)) as c:
        yield c


def step(client):
    return client.portal.call(client.app.state.runner.step)


def open_one(client, item, **changes):
    client.post(URL, json={**item, **changes})
    step(client)


def ids(response):
    return [i["display_id"] for i in response.json()["incidents"]]


def test_empty_list(client):
    assert client.get("/incidents").json() == {"incidents": []}


def test_list_is_newest_first_and_filters_by_status_and_service(client, item):
    open_one(client, item)
    open_one(client, item, service="search-api")
    assert ids(client.get("/incidents")) == ["INC-2", "INC-1"]
    assert ids(client.get("/incidents?service=search-api")) == ["INC-2"]
    client.post("/incidents/1/ack", json={"actor": "colin"})
    assert ids(client.get("/incidents?status=ack")) == ["INC-1"]
    assert ids(client.get("/incidents?status=open")) == ["INC-2"]
    assert ids(client.get("/incidents?limit=1")) == ["INC-2"]


@pytest.mark.parametrize("query", ["status=recovering", "limit=0", "limit=1001"])
def test_bad_list_query_is_422(client, query):
    assert client.get(f"/incidents?{query}").status_code == 422


def test_detail_has_timeline_members_children_and_notifications(client, item):
    open_one(client, item)
    body = client.get("/incidents/1").json()
    assert body["incident"]["display_id"] == "INC-1"
    assert body["incident"]["status"] == "open"
    assert [e["kind"] for e in body["timeline"]] == ["opened", "alerts_attached"]
    [member] = body["members"]
    assert (member["source"], member["status"], member["alerts"]) == ("legacy-monitor", "firing", 1)
    assert body["children"] == []
    [notification] = body["notifications"]
    assert (notification["outcome"], notification["level"], notification["teams"]) == ("sent", "page", ["sre"])


def test_unknown_incident_is_404(client):
    assert client.get("/incidents/99").status_code == 404
    assert client.post("/incidents/99/ack", json={"actor": "colin"}).status_code == 404


def test_ack_locks_and_records_the_actor(client, item):
    open_one(client, item)
    response = client.post("/incidents/1/ack", json={"actor": "colin"})
    assert response.status_code == 200
    incident = response.json()["incident"]
    assert (incident["status"], incident["manual_lock"]) == ("ack", True)
    assert client.get("/incidents/1").json()["timeline"][-1] | {"at": None, "detail": None} == {
        "at": None, "kind": "acked", "actor": "colin", "detail": None}


def test_resolve_then_manual_reopen(client, item, clock):
    open_one(client, item)
    clock.advance(300)
    assert client.post("/incidents/1/resolve", json={"actor": "colin"}).json()["incident"]["status"] == "resolved"
    reopened = client.post("/incidents/1/reopen", json={"actor": "colin"}).json()["incident"]
    assert (reopened["status"], reopened["manual_lock"], reopened["resolved_at"]) == ("open", True, None)
    kinds = [e["kind"] for e in client.get("/incidents/1").json()["timeline"]]
    assert kinds[-2:] == ["resolved", "manual_reopen"]


@pytest.mark.parametrize("first, then", [("resolve", "ack"), ("ack", "reopen"), ("ack", "ack")])
def test_transition_not_allowed_is_409_and_changes_nothing(client, item, first, then):
    open_one(client, item)
    client.post(f"/incidents/1/{first}", json={"actor": "colin"})
    before = client.get("/incidents/1").json()
    response = client.post(f"/incidents/1/{then}", json={"actor": "colin"})
    assert response.status_code == 409
    assert client.get("/incidents/1").json() == before


@pytest.mark.parametrize("body", [{}, {"actor": ""}, {"actor": "x" * 101}])
def test_actor_is_required(client, item, body):
    open_one(client, item)
    assert client.post("/incidents/1/ack", json=body).status_code == 422


def test_manual_actions_are_notified_only_as_the_routing_policy_says(client, item):
    open_one(client, item)
    client.post("/incidents/1/resolve", json={"actor": "colin"})
    step(client)
    sent = [(n["kind"], n["level"]) for n in client.get("/incidents/1").json()["notifications"]]
    assert sent == [("opened", "page"), ("resolved", "info")]
