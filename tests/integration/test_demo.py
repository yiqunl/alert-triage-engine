"""演示页面（D1）：页面本身、场景时间表、最近通知接口。页面里的 JavaScript 由浏览器手动验证。"""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from alert_triage.app import create_app
from alert_triage.clock import FakeClock
from alert_triage.generators.catalog import SCENARIOS

FIXTURE = Path(__file__).parent.parent / "fixtures" / "generic_alert.json"
NOW = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(db_path=str(tmp_path / "demo.db"), clock=FakeClock(NOW), correlate_interval=None)) as c:
        yield c


def step(client):
    client.portal.call(client.app.state.runner.step)


def test_page_is_html_and_every_endpoint_it_calls_exists(client):
    response = client.get("/demo")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    page = response.text
    assert "<title>AlertTriage demo</title>" in page
    assert "https://" not in page and "http://" not in page     # 不从网上加载任何东西
    # 页面轮询的只读接口：字符串在页面里，且接口真的能用
    for path in ("/demo/scenarios", "/incidents?limit=100", "/health", "/notifications?limit=50"):
        assert f'"{path}"' in page
        assert client.get(path).status_code == 200, path
    assert "/alerts/generic?source=demo-form" in page


def test_page_uses_the_api_for_every_manual_operation(client):
    """D2：人工操作都调 api 模块的接口（规则在服务端），页面里没有另一套。"""
    page = client.get("/demo").text
    for action in ("ack", "resolve", "reopen", "split", "link", "rca"):
        assert f"/incidents/${{selected}}/{action}" in page or f"/incidents/${{i.id}}/{action}" in page \
            or f"/incidents/${{d.incident.id}}/{action}" in page, action
    assert '"suspected_upstream_root"' in page    # 挂接时预选疑似根因


def test_live_scenarios_exclude_flapping(client):
    names = [s["name"] for s in client.get("/demo/scenarios").json()["scenarios"]]
    assert names == ["storm", "cascade", "cascade-reversed", "cascade-storm", "slow-burn"]
    storm = client.get("/demo/scenarios").json()["scenarios"][0]
    assert storm["requests"] == len(SCENARIOS["storm"]().steps)


def test_every_live_scenario_says_what_it_tests_and_what_to_look_for(client):
    """给评审看的说明：每个场景都有，而且页面会显示（说明的内容和 tests/scenario 的断言一致，人工核对过）。"""
    for scenario in client.get("/demo/scenarios").json()["scenarios"]:
        assert scenario["purpose"].strip() and scenario["look_for"].strip(), scenario["name"]
    page = client.get("/demo").text
    assert "${esc(s.purpose)}" in page and "${esc(s.look_for)}" in page
    assert "report flapping" in page


def test_schedule_is_scaled_and_starts_now(client):
    plan = client.get("/demo/scenarios/cascade?speed=10").json()
    original = SCENARIOS["cascade"]()
    assert plan["speed"] == 10
    assert [s["at_seconds"] for s in plan["steps"]] == [
        round(s.at.total_seconds() / 10, 3) for s in original.steps]
    first = plan["steps"][0]
    assert first["path"].startswith("/alerts/generic?source=")
    # generic 的时间是 Unix 秒：第一步的告警从"现在"开始
    assert first["body"][0]["occurred_at"] == int(NOW.timestamp())
    at = [s["at_seconds"] for s in plan["steps"]]
    assert at == sorted(at)


def test_schedule_bodies_are_accepted_by_ingest(client):
    for s in client.get("/demo/scenarios/cascade?speed=100").json()["steps"]:
        assert client.post(s["path"], json=s["body"]).status_code == 200
    step(client)
    assert client.get("/health").json()["conservation"]["balanced"] is True
    assert len(client.get("/incidents").json()["incidents"]) == 3


def test_alertmanager_schedule_uses_iso_times_from_now(client):
    first = client.get("/demo/scenarios/storm?speed=20").json()["steps"][0]
    assert first["path"].startswith("/alerts/alertmanager?source=")
    starts = datetime.fromisoformat(first["body"]["alerts"][0]["startsAt"].replace("Z", "+00:00"))
    assert NOW <= starts < NOW + timedelta(seconds=10)


@pytest.mark.parametrize("speed", ["0", "0.5", "101", "fast"])
def test_bad_speed_is_422(client, speed):
    assert client.get(f"/demo/scenarios/storm?speed={speed}").status_code == 422


@pytest.mark.parametrize("name", ["flapping", "nope"])
def test_unknown_or_non_live_scenario_is_404(client, name):
    assert client.get(f"/demo/scenarios/{name}").status_code == 404


def test_recent_notifications_newest_first_with_limit(client):
    assert client.get("/notifications").json() == {"notifications": []}
    item = json.loads(FIXTURE.read_text(encoding="utf-8"))
    del item["event_id"]
    client.post("/alerts/generic?source=demo-form", json=item)
    client.post("/alerts/generic?source=demo-form", json={**item, "service": "search-api"})
    step(client)
    notes = client.get("/notifications").json()["notifications"]
    assert [n["incident"] for n in notes] == ["INC-2", "INC-1"]
    assert notes[0]["outcome"] == "sent" and notes[0]["level"] == "page"
    assert len(client.get("/notifications?limit=1").json()["notifications"]) == 1


@pytest.mark.parametrize("limit", ["0", "1001"])
def test_bad_notification_limit_is_422(client, limit):
    assert client.get(f"/notifications?limit={limit}").status_code == 422


def test_group_column_covers_children_roots_and_standalone_incidents(client):
    """Group 列三种情况都有文字，不留空白（页面的 JavaScript 没有自动化测试，这里只查文案在）。"""
    page = client.get("/demo").text
    for text in ("child of INC-", "root of ${n}", '"standalone"'):
        assert text in page


def test_page_explains_that_scenarios_reuse_earlier_incidents(client):
    """场景共用一套服务名：接连运行会归入或重开之前的事件（根目录第 7 条），页面要说清楚、指向 reset。"""
    page = client.get("/demo").text
    assert 'id="reuse-hint"' in page and "reopen window" in page and "Reset demo data" in page
    # 点 Run 时库里已有事件就再提醒一次
    assert 'id="reuse-note"' in page and '"/incidents?limit=1"' in page
