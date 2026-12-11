"""拆分（A2）：移走成员和告警、两边加锁、之后的告警按成员归属、错误码、守恒。

成员 = 同一来源 + 同一 label_hash：这里用不同的 host 标签造出同一指纹下的不同成员
（默认指纹规则去掉 host）。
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
    with TestClient(create_app(db_path=str(tmp_path / "split.db"), clock=clock, correlate_interval=None)) as c:
        yield c


def send(client, host, state="triggered", at=T, priority="P2"):
    item = json.loads(FIXTURE.read_text(encoding="utf-8"))
    item.update(state=state, occurred_at=at, priority=priority, tags={"host": host})
    del item["event_id"]
    assert client.post(URL, json=item).status_code == 200
    client.portal.call(client.app.state.runner.step)


def detail(client, incident_id):
    return client.get(f"/incidents/{incident_id}").json()


def member(client, incident_id, host):
    return next({"source": x["source"], "label_hash": x["label_hash"]}
                for x in detail(client, incident_id)["members"] if x["labels"]["host"] == host)


def hosts(client, incident_id):
    return sorted(x["labels"]["host"] for x in detail(client, incident_id)["members"])


def split(client, hosts_to_move, incident_id=1, actor="colin"):
    members = [member(client, incident_id, h) for h in hosts_to_move]
    return client.post(f"/incidents/{incident_id}/split", json={"actor": actor, "members": members})


@pytest.fixture
def three_hosts(client):
    for host in ("db-1", "db-2", "db-3"):
        send(client, host)
    assert hosts(client, 1) == ["db-1", "db-2", "db-3"]
    return client


def test_split_moves_members_and_their_alerts_and_locks_both(three_hosts):
    client = three_hosts
    response = split(client, ["db-3"])
    assert response.status_code == 200
    body = response.json()
    assert body["split"]["display_id"] == "INC-2"
    assert (body["split"]["status"], body["split"]["manual_lock"]) == ("open", True)
    assert body["incident"]["manual_lock"] is True
    assert hosts(client, 1) == ["db-1", "db-2"]
    assert hosts(client, 2) == ["db-3"]
    assert body["split"]["fingerprint"] == body["incident"]["fingerprint"]

    original, new = detail(client, 1)["timeline"][-1], detail(client, 2)["timeline"][0]
    assert (original["kind"], original["actor"], original["detail"]) == (
        "split", "colin", {"incident": 2, "members": 1, "alerts": 1})
    assert (new["kind"], new["actor"], new["detail"]["incident"]) == ("split_from", "colin", 1)
    conservation = client.get("/health").json()["conservation"]
    assert (conservation["attached"], conservation["balanced"]) == (3, True)


def test_split_is_not_notified(three_hosts):
    client = three_hosts
    split(client, ["db-3"])
    client.portal.call(client.app.state.runner.step)
    assert detail(client, 2)["notifications"] == []
    assert len(detail(client, 1)["notifications"]) == 1  # 只有最初开事件的那一次 page


def test_later_alerts_follow_their_member_and_new_members_stay_with_the_original(three_hosts):
    client = three_hosts
    split(client, ["db-3"])
    send(client, "db-3", state="resolved", at=T + 60)     # resolved 跟着它的 firing 去了新事件
    send(client, "db-3", at=T + 120)                      # 同一成员又一次 firing
    send(client, "db-1", state="resolved", at=T + 60)
    send(client, "db-1", at=T + 120)                      # 留下的成员仍在原事件
    send(client, "db-9")                                  # 从没出现过的成员归原事件
    assert hosts(client, 1) == ["db-1", "db-2", "db-9"]
    assert hosts(client, 2) == ["db-3"]
    [db3] = detail(client, 2)["members"]
    assert (db3["alerts"], db3["status"]) == (3, "firing")
    assert client.get("/health").json()["conservation"]["balanced"]


def test_when_the_split_incident_is_closed_its_member_goes_back_to_the_original(three_hosts, clock):
    client = three_hosts
    split(client, ["db-3"])
    send(client, "db-3", state="resolved", at=T + 60)
    client.post("/incidents/2/resolve", json={"actor": "colin"})
    send(client, "db-3", at=T + 120)
    assert hosts(client, 1) == ["db-1", "db-2", "db-3"]
    assert [i["display_id"] for i in client.get("/incidents").json()["incidents"]] == ["INC-2", "INC-1"]


def test_new_incident_severity_comes_from_the_moved_members(client):
    send(client, "db-1", priority="P2")
    send(client, "db-2", priority="P4")
    body = split(client, ["db-2"]).json()
    assert (body["incident"]["severity"], body["split"]["severity"]) == ("P2", "P4")


def test_a_side_left_with_only_resolved_members_starts_recovering(three_hosts):
    client = three_hosts
    send(client, "db-3", state="resolved", at=T + 60)
    body = split(client, ["db-3"]).json()
    assert body["split"]["recovered_at"] is not None
    assert body["incident"]["recovered_at"] is None
    assert detail(client, 2)["timeline"][-1]["kind"] == "recovered"


def test_split_keeps_the_parent(client):
    # 拆分不改二级关联：新事件挂在同一个父事件下
    item = json.loads(FIXTURE.read_text(encoding="utf-8"))
    client.post(URL, json={**item, "service": "orders-db", "event_id": "a"})
    for host in ("gw-1", "gw-2"):
        client.post(URL, json={**item, "service": "gateway", "event_id": host, "tags": {"host": host}})
    client.portal.call(client.app.state.runner.step)
    child = next(i for i in client.get("/incidents").json()["incidents"] if i["service"] == "gateway")
    assert child["parent_id"] == 1
    body = split(client, ["gw-2"], incident_id=child["id"]).json()
    assert body["split"]["parent_id"] == 1
    assert sorted(detail(client, 1)["children"]) == sorted([child["display_id"], body["split"]["display_id"]])


def test_unknown_incident_is_404(client):
    response = client.post("/incidents/9/split", json={"actor": "colin", "members": []})
    assert response.status_code == 404


def test_resolved_incident_cannot_be_split(three_hosts):
    client = three_hosts
    members = [member(client, 1, "db-3")]
    client.post("/incidents/1/resolve", json={"actor": "colin"})
    response = client.post("/incidents/1/split", json={"actor": "colin", "members": members})
    assert response.status_code == 409


@pytest.mark.parametrize("choose", [
    lambda c: [],                                                         # 一个都没选
    lambda c: [member(c, 1, h) for h in ("db-1", "db-2", "db-3")],        # 全部成员
    lambda c: [{"source": "legacy-monitor", "label_hash": "nope"}],       # 不是这个事件的成员
])
def test_bad_member_choices_are_422_and_change_nothing(three_hosts, choose):
    client = three_hosts
    before = detail(client, 1)
    response = client.post("/incidents/1/split", json={"actor": "colin", "members": choose(client)})
    assert response.status_code == 422
    assert detail(client, 1) == before
    assert client.get("/incidents").json()["incidents"][0]["display_id"] == "INC-1"


def test_actor_is_required(three_hosts):
    response = three_hosts.post("/incidents/1/split", json={"members": [member(three_hosts, 1, "db-1")]})
    assert response.status_code == 422
