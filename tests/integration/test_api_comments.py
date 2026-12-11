"""人工操作的 comment：每个人工操作都可以带一条操作人写的说明，记在这次操作的时间线条目里。

依赖图（rules/dependencies.toml）：checkout-api -> orders-db。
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
def client(tmp_path):
    with TestClient(create_app(db_path=str(tmp_path / "comments.db"), clock=FakeClock(NOW),
                               correlate_interval=None)) as c:
        yield c


def send(client, host="db-1", service="payment-db", step=True):
    item = json.loads(FIXTURE.read_text(encoding="utf-8"))
    item.update(service=service, occurred_at=T, tags={"host": host})
    del item["event_id"]
    client.post(URL, json=item)
    if step:
        client.portal.call(client.app.state.runner.step)


def last(client, incident_id):
    return client.get(f"/incidents/{incident_id}").json()["timeline"][-1]


@pytest.mark.parametrize("action", ["ack", "resolve"])
def test_ack_and_resolve_record_the_comment_with_the_actor(client, action):
    send(client)
    response = client.post(f"/incidents/1/{action}", json={"actor": "colin", "comment": "db failover in progress"})
    assert response.status_code == 200
    entry = last(client, 1)
    assert (entry["actor"], entry["detail"]["comment"]) == ("colin", "db failover in progress")


def test_reopen_records_the_comment(client):
    send(client)
    client.post("/incidents/1/resolve", json={"actor": "colin"})
    client.post("/incidents/1/reopen", json={"actor": "colin", "comment": "lag is back"})
    entry = last(client, 1)
    assert (entry["kind"], entry["detail"]["comment"]) == ("manual_reopen", "lag is back")


def test_without_a_comment_there_is_no_comment_key(client):
    send(client)
    client.post("/incidents/1/ack", json={"actor": "colin"})
    assert "comment" not in last(client, 1)["detail"]


@pytest.mark.parametrize("raw, stored", [("  rolled back v1.2.3 \n", "rolled back v1.2.3"), ("   ", None),
                                         ("", None), (None, None)])
def test_comment_is_trimmed_and_blank_means_none(client, raw, stored):
    send(client)
    client.post("/incidents/1/ack", json={"actor": "colin", "comment": raw})
    assert last(client, 1)["detail"].get("comment") == stored


def test_comment_length_limit(client):
    send(client)
    before = client.get("/incidents/1").json()
    assert client.post("/incidents/1/ack", json={"actor": "colin", "comment": "x" * 1001}).status_code == 422
    assert client.get("/incidents/1").json() == before        # 被拒绝的操作什么都不改
    assert client.post("/incidents/1/ack", json={"actor": "colin", "comment": "x" * 1000}).status_code == 200


def test_comment_must_be_text(client):
    send(client)
    assert client.post("/incidents/1/ack", json={"actor": "colin", "comment": 42}).status_code == 422


def test_refused_action_does_not_record_its_comment(client):
    send(client)
    client.post("/incidents/1/resolve", json={"actor": "colin"})
    before = client.get("/incidents/1").json()["timeline"]
    assert client.post("/incidents/1/ack", json={"actor": "colin", "comment": "too late"}).status_code == 409
    assert client.get("/incidents/1").json()["timeline"] == before


def test_split_records_the_comment_on_both_incidents(client):
    send(client, "db-1", step=False)
    send(client, "db-2")
    member = client.get("/incidents/1").json()["members"][0]
    client.post("/incidents/1/split", json={"actor": "colin", "comment": "db-1 is a separate disk issue",
                                            "members": [{"source": member["source"],
                                                         "label_hash": member["label_hash"]}]})
    assert last(client, 1)["detail"]["comment"] == "db-1 is a separate disk issue"
    assert client.get("/incidents/2").json()["timeline"][0]["detail"]["comment"] == "db-1 is a separate disk issue"


def test_link_records_the_comment_on_both_incidents(client):
    send(client, "checkout-1", service="checkout-api")   # INC-1：组的根
    send(client, "orders-db-1", service="orders-db")     # INC-2：更上游、后到
    client.post("/incidents/1/link", json={"actor": "colin", "parent_id": 2, "comment": "confirmed: db is the cause"})
    assert last(client, 1)["detail"]["comment"] == "confirmed: db is the cause"
    assert last(client, 2)["detail"]["comment"] == "confirmed: db is the cause"


def test_comment_is_stored_as_written_and_shows_in_the_rca_timeline(client):
    send(client)
    client.post("/incidents/1/ack", json={"actor": "colin", "comment": "<b>not html</b> | piped"})
    assert last(client, 1)["detail"]["comment"] == "<b>not html</b> | piped"   # 转义是展示层的事
    assert "comment=<b>not html</b> \\| piped" in client.get("/incidents/1/rca").text


def test_page_sends_the_comment_with_every_manual_action(client):
    page = client.get("/demo").text
    assert 'id="comment"' in page
    assert "if (comment) body = {...body, comment};" in page
