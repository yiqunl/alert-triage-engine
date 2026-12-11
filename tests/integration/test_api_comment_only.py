"""单独评论：不伴随任何操作，只追加一条时间线；任何状态都可以；不改事件、不加锁、不通知。"""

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
    with TestClient(create_app(db_path=str(tmp_path / "comment.db"), clock=clock, correlate_interval=None)) as c:
        yield c


def step(client):
    client.portal.call(client.app.state.runner.step)


def send(client, service="payment-db", state="triggered"):
    item = json.loads(FIXTURE.read_text(encoding="utf-8"))
    item.update(service=service, state=state, occurred_at=T, tags={"host": "db-1"})
    del item["event_id"]
    client.post(URL, json=item)
    step(client)


def comment(client, incident_id, text="replica 2 is behind, checking disk", actor="colin"):
    return client.post(f"/incidents/{incident_id}/comment", json={"actor": actor, "comment": text})


def detail(client, incident_id):
    return client.get(f"/incidents/{incident_id}").json()


def test_records_one_timeline_entry_with_actor_and_comment(client, clock):
    send(client)
    clock.advance(60)
    response = comment(client, 1, "  replica 2 is behind  ")
    assert response.status_code == 200
    assert response.json()["entry"] == {"at": "2026-12-11T10:01:00+00:00", "kind": "commented", "actor": "colin",
                                        "detail": {"comment": "replica 2 is behind"}}
    assert detail(client, 1)["timeline"][-1] == response.json()["entry"]


def test_does_not_change_the_incident_or_lock_it(client):
    send(client)
    before = detail(client, 1)["incident"]
    comment(client, 1)
    after = detail(client, 1)["incident"]
    assert after == before
    assert after["manual_lock"] is False
    # 没加锁：引擎照常改它（恢复）
    send(client, state="resolved")
    assert detail(client, 1)["incident"]["recovered_at"] is not None


@pytest.mark.parametrize("prepare", ["open", "ack", "resolved"])
def test_any_state_can_be_commented(client, prepare):
    send(client)
    if prepare != "open":
        client.post(f"/incidents/1/{'ack' if prepare == 'ack' else 'resolve'}", json={"actor": "colin"})
    assert comment(client, 1).status_code == 200
    assert detail(client, 1)["incident"]["status"] == prepare


def test_several_comments_keep_their_order(client, clock):
    send(client)
    for text in ("first look", "found it", "fixed"):
        clock.advance(1)
        comment(client, 1, text)
    comments = [e["detail"]["comment"] for e in detail(client, 1)["timeline"] if e["kind"] == "commented"]
    assert comments == ["first look", "found it", "fixed"]


def test_is_not_notified(client):
    send(client)
    step(client)
    before = client.get("/notifications").json()["notifications"]
    comment(client, 1)
    step(client)
    assert client.get("/notifications").json()["notifications"] == before


def test_shows_in_the_rca_draft(client):
    send(client)
    comment(client, 1, "replica 2 is behind")
    rca = client.get("/incidents/1/rca").text
    assert "| commented | colin | comment=replica 2 is behind |" in rca


def test_unknown_incident_is_404(client):
    assert comment(client, 9).status_code == 404


@pytest.mark.parametrize("body", [
    {"actor": "colin"},                               # 没有 comment
    {"actor": "colin", "comment": ""},
    {"actor": "colin", "comment": "   \n "},          # 只有空白
    {"actor": "colin", "comment": "x" * 1001},
    {"comment": "hi"},                                # 没有 actor
    {"actor": "", "comment": "hi"},
])
def test_bad_body_is_422_and_adds_nothing(client, body):
    send(client)
    before = detail(client, 1)["timeline"]
    assert client.post("/incidents/1/comment", json=body).status_code == 422
    assert detail(client, 1)["timeline"] == before


def test_the_longest_comment_is_accepted(client):
    send(client)
    assert comment(client, 1, "x" * 1000).status_code == 200


def test_page_has_an_add_comment_button(client):
    page = client.get("/demo").text
    assert 'id="act-comment"' in page and "/incidents/${selected}/comment" in page
