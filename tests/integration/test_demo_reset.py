"""演示的"清空数据"：开关默认关闭（404、什么都不删）；打开时库和内存一起归零，规则历史保留。"""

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


def make_client(tmp_path, demo_reset):
    return TestClient(create_app(db_path=str(tmp_path / "reset.db"), clock=FakeClock(NOW),
                                 correlate_interval=None, demo_reset=demo_reset))


@pytest.fixture
def client(tmp_path):
    with make_client(tmp_path, True) as c:
        yield c


def step(client):
    client.portal.call(client.app.state.runner.step)


def send(client, host="db-1", service="payment-db", process=True):
    item = json.loads(FIXTURE.read_text(encoding="utf-8"))
    item.update(service=service, occurred_at=T, tags={"host": host})
    del item["event_id"]
    assert client.post(URL, json=item).status_code == 200
    if process:
        step(client)


def reset(client, actor="colin"):
    return client.post("/demo/reset", json={"actor": actor})


def test_disabled_by_default_is_404_and_deletes_nothing(tmp_path, monkeypatch):
    monkeypatch.delenv("ALERT_TRIAGE_DEMO_RESET", raising=False)
    with make_client(tmp_path, None) as c:
        send(c)
        assert reset(c).status_code == 404
        assert len(c.get("/incidents").json()["incidents"]) == 1
        assert c.get("/demo/scenarios").json()["reset_enabled"] is False


@pytest.mark.parametrize("value, enabled", [("1", True), ("true", True), ("YES", True), ("0", False),
                                            ("", False), ("on", False)])
def test_env_flag_values(tmp_path, monkeypatch, value, enabled):
    monkeypatch.setenv("ALERT_TRIAGE_DEMO_RESET", value)
    with make_client(tmp_path, None) as c:
        assert c.get("/demo/scenarios").json()["reset_enabled"] is enabled


def test_reset_empties_everything_and_health_balances_at_zero(client):
    send(client, "db-1")
    send(client, "db-1")                                    # 重复投递
    send(client, "db-2", service="search-api")
    client.post("/incidents/1/ack", json={"actor": "colin", "comment": "on it"})
    step(client)
    assert client.get("/notifications").json()["notifications"]
    response = reset(client)
    assert response.status_code == 200
    body = response.json()
    assert body["reset_by"] == "colin"
    assert body["deleted"]["incidents"] == 2 and body["deleted"]["alerts"] == 2
    assert client.get("/incidents").json() == {"incidents": []}
    assert client.get("/notifications").json() == {"notifications": []}
    health = client.get("/health").json()
    assert health["conservation"] == {"received": 0, "rejected": 0, "duplicate": 0, "attached": 0,
                                      "suppressed": 0, "pending": 0, "balanced": True}
    assert health["ingest"] == {}
    assert health["ingest_rate_per_second"] == 0
    assert (health["correlate"]["queue_depth"], health["correlate"]["errors"]) == (0, 0)


def test_after_reset_the_first_incident_is_inc_1_and_notifies(client):
    send(client)
    send(client, service="search-api")
    reset(client)
    send(client, service="orders-db")
    step(client)
    assert [i["display_id"] for i in client.get("/incidents").json()["incidents"]] == ["INC-1"]
    notes = client.get("/notifications").json()["notifications"]
    assert [(n["incident"], n["kind"], n["level"]) for n in notes] == [("INC-1", "opened", "page")]


def test_alerts_still_queued_are_dropped_with_the_database(client):
    send(client, process=False)                              # 已落库、还在队列里
    assert client.get("/health").json()["correlate"]["queue_depth"] == 1
    reset(client)
    assert client.get("/health").json()["correlate"]["queue_depth"] == 0
    step(client)                                             # 不会去处理已经不存在的告警
    assert client.get("/incidents").json() == {"incidents": []}
    assert client.get("/health").json()["correlate"]["errors"] == 0


def test_rule_history_is_kept(client):
    """版本号保护靠规则历史（根目录第 13 条），清空演示数据不能把它也清掉。"""
    kinds = ("fingerprint", "correlate", "dependencies", "teams")
    # 连接属于应用线程，在那个线程里读
    known = lambda: client.portal.call(  # noqa: E731
        lambda: {kind: client.app.state.rule_history.known(kind) for kind in kinds})
    before = known()
    assert all(before.values())
    reset(client)
    assert known() == before


@pytest.mark.parametrize("body", [{}, {"actor": ""}, {"actor": "x" * 101}])
def test_bad_body_is_422_and_deletes_nothing(client, body):
    send(client)
    assert client.post("/demo/reset", json=body).status_code == 422
    assert len(client.get("/incidents").json()["incidents"]) == 1


def test_page_has_a_reset_button_that_stops_sending_first(client):
    page = client.get("/demo").text
    assert 'id="reset"' in page and '"/demo/reset"' in page
    handler = page[page.index('$("reset").addEventListener'):]
    assert handler.index("confirm(") < handler.index("stopScenario()") < handler.index('"/demo/reset"')


def test_compose_enables_it():
    # 读的是仓库里的 docker-compose.yml。镜像里没有这个文件（只复制了运行和测试需要的），
    # 在容器里跑测试时跳过；本地和 CI 从仓库根目录跑，照常检查。
    path = Path(__file__).parent.parent.parent / "docker-compose.yml"
    if not path.exists():
        pytest.skip("docker-compose.yml is not in the image; checked from the repository checkout")
    assert 'ALERT_TRIAGE_DEMO_RESET: "1"' in path.read_text(encoding="utf-8")
