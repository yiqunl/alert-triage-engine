"""人工挂接（A3）：确认疑似更上游根因，把组的根挂到它下面；子事件跟着移、仍是一层；错误码。

依赖图（rules/dependencies.toml）：gateway -> checkout-api -> orders-db。
先开 checkout-api（组的根）、再开 gateway（挂到 checkout-api 下）、最后开 orders-db：
不做 re-root，orders-db 自己是一个组，checkout-api 的时间线记"疑似更上游根因"。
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
    with TestClient(create_app(db_path=str(tmp_path / "link.db"), clock=clock, correlate_interval=None)) as c:
        yield c


def send(client, service, priority="P2", at=T):
    item = json.loads(FIXTURE.read_text(encoding="utf-8"))
    item.update(service=service, priority=priority, occurred_at=at, tags={"host": f"{service}-1"})
    del item["event_id"]
    client.post(URL, json=item)
    client.portal.call(client.app.state.runner.step)


def detail(client, incident_id):
    return client.get(f"/incidents/{incident_id}").json()


def link(client, child, parent, actor="colin"):
    return client.post(f"/incidents/{child}/link", json={"actor": actor, "parent_id": parent})


@pytest.fixture
def reversed_cascade(client, clock):
    send(client, "checkout-api")   # INC-1：组的根
    clock.advance(30)
    send(client, "gateway")        # INC-2：挂到 INC-1 下
    clock.advance(30)
    send(client, "orders-db")      # INC-3：更上游，后到，自己一个组
    assert [(i["id"], i["parent_id"]) for i in client.get("/incidents").json()["incidents"]] == [
        (3, None), (2, 1), (1, None)]
    assert "suspected_upstream_root" in [e["kind"] for e in detail(client, 1)["timeline"]]
    return client


def test_linking_a_group_root_moves_its_children_too(reversed_cascade):
    client = reversed_cascade
    response = link(client, 1, 3)
    assert response.status_code == 200
    body = response.json()
    assert (body["incident"]["parent_id"], body["incident"]["manual_lock"]) == (3, True)
    assert body["parent"]["manual_lock"] is False   # 父事件的归属和状态没变，不加锁
    gateway = detail(client, 2)["incident"]
    assert (gateway["parent_id"], gateway["manual_lock"]) == (3, True)  # 仍然只有一层
    assert detail(client, 3)["children"] == ["INC-1", "INC-2"]
    assert detail(client, 1)["children"] == []


def test_both_timelines_record_who_linked_and_whether_the_graph_agrees(reversed_cascade):
    client = reversed_cascade
    link(client, 1, 3)
    child = detail(client, 1)["timeline"][-1]
    assert (child["kind"], child["actor"]) == ("linked_to_parent", "colin")
    assert child["detail"] | {"graph_version": None} == {
        "parent": 3, "root_service": "orders-db", "manual": True, "in_dependency_graph": True,
        "graph_version": None}
    parent = detail(client, 3)["timeline"][-1]
    assert (parent["kind"], parent["actor"], parent["detail"]["moved_children"]) == ("child_linked", "colin", [2])
    moved = detail(client, 2)["timeline"][-1]
    assert (moved["kind"], moved["detail"]["via"]) == ("linked_to_parent", 1)


def test_after_linking_the_former_root_no_longer_pages(reversed_cascade):
    client = reversed_cascade
    link(client, 1, 3)
    send(client, "checkout-api", priority="P1", at=T + 300)   # 升级：子事件的升级被抑制
    assert detail(client, 1)["incident"]["severity"] == "P1"
    assert client.get("/health").json()["notify"]["suppressed_by_reason"] == {"child_of_parent": 1}
    # 挂接之前发过的两条（开事件、疑似根因）不变；升级没有再 page
    assert [n["kind"] for n in detail(client, 1)["notifications"] if n["outcome"] == "sent"] == [
        "opened", "suspected_upstream_root"]


def test_a_person_can_still_resolve_the_new_root_before_its_children(reversed_cascade):
    client = reversed_cascade
    link(client, 1, 3)
    # 父事件等子事件关闭（第 7 条）只约束自动关闭；人工关闭不受限制，子事件不受影响
    client.post("/incidents/3/resolve", json={"actor": "colin"})
    assert detail(client, 3)["incident"]["status"] == "resolved"
    assert detail(client, 1)["incident"]["status"] == "open"     # 子事件不受影响


def test_parent_outside_the_dependency_graph_is_allowed_and_noted(client, clock):
    send(client, "orders-db")
    clock.advance(30)
    send(client, "search-api")
    assert link(client, 2, 1).status_code == 200
    assert detail(client, 2)["timeline"][-1]["detail"]["in_dependency_graph"] is False


def test_unknown_child_or_parent_is_404(reversed_cascade):
    assert link(reversed_cascade, 9, 3).status_code == 404
    assert link(reversed_cascade, 1, 9).status_code == 404


def test_linking_under_itself_is_422(reversed_cascade):
    assert link(reversed_cascade, 3, 3).status_code == 422


@pytest.mark.parametrize("child, parent, why", [
    (2, 3, "child is already in a group"),
    (3, 2, "parent is a child: two levels"),
    (1, 2, "parent is the child's own child"),
])
def test_links_that_break_one_level_groups_are_409_and_change_nothing(reversed_cascade, child, parent, why):
    client = reversed_cascade
    before = [detail(client, i) for i in (1, 2, 3)]
    assert link(client, child, parent).status_code == 409, why
    assert [detail(client, i) for i in (1, 2, 3)] == before


@pytest.mark.parametrize("resolved", [1, 3])
def test_resolved_child_or_parent_is_409(reversed_cascade, resolved):
    client = reversed_cascade
    if resolved == 1:
        client.post("/incidents/2/resolve", json={"actor": "colin"})
    client.post(f"/incidents/{resolved}/resolve", json={"actor": "colin"})
    assert link(client, 1, 3).status_code == 409


@pytest.mark.parametrize("body", [{"parent_id": 3}, {"actor": "colin"}, {"actor": "colin", "parent_id": "x"}])
def test_bad_body_is_422(reversed_cascade, body):
    assert reversed_cascade.post("/incidents/1/link", json=body).status_code == 422
