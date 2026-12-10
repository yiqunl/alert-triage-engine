"""接入接口的集成测试：HTTP -> 转换 -> 落库 -> 计数，用真实的 SQLite 文件。"""

import copy
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from alert_triage.app import create_app
from alert_triage.clock import FakeClock
from alert_triage.storage.alerts import AlertRepository

FIXTURE = Path(__file__).parent.parent / "fixtures" / "alertmanager_webhook.json"
NOW = datetime(2026, 12, 9, 10, 1, tzinfo=timezone.utc)
URL = "/alerts/alertmanager?source=prom-prod-east"


@pytest.fixture
def webhook():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


@pytest.fixture
def db_path(tmp_path):
    return str(tmp_path / "alerts.db")


@pytest.fixture
def client(db_path):
    app = create_app(db_path=db_path, clock=FakeClock(NOW))
    # with 语句会触发 lifespan：启动时打开数据库连接，结束时关闭
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c


def stored_rows(db_path):
    conn = sqlite3.connect(db_path)
    rows = conn.execute("SELECT source, status, delivery_count FROM alerts").fetchall()
    conn.close()
    return rows


def ingest_counts(client, source="prom-prod-east"):
    return client.get("/health").json()["ingest"][source]


def assert_conserved(client):
    for counts in client.get("/health").json()["ingest"].values():
        assert counts["received"] == counts["accepted"] + counts["duplicate"] + counts["rejected"]


# ---------- 正常链路 ----------

def test_webhook_is_accepted_and_stored(client, db_path, webhook):
    response = client.post(URL, json=webhook)
    assert response.status_code == 200
    assert response.json() == {"results": [{"index": 0, "outcome": "accepted"}]}
    assert stored_rows(db_path) == [("prom-prod-east", "firing", 1)]


def test_same_webhook_twice_is_duplicate(client, db_path, webhook):
    # 模拟 Alertmanager 按 repeat_interval 重复发送同一个告警
    client.post(URL, json=webhook)
    response = client.post(URL, json=webhook)
    assert response.json() == {"results": [{"index": 0, "outcome": "duplicate"}]}
    assert stored_rows(db_path) == [("prom-prod-east", "firing", 2)]


def test_firing_then_resolved_are_two_records(client, db_path, webhook):
    client.post(URL, json=webhook)
    resolved = copy.deepcopy(webhook)
    resolved["alerts"][0]["status"] = "resolved"
    resolved["alerts"][0]["endsAt"] = "2026-12-09T10:00:50Z"
    assert client.post(URL, json=resolved).json()["results"][0]["outcome"] == "accepted"
    assert sorted(r[1] for r in stored_rows(db_path)) == ["firing", "resolved"]


def test_mixed_batch_reports_each_alert(client, db_path, webhook):
    good = webhook["alerts"][0]
    bad = copy.deepcopy(good)
    del bad["labels"]["service"]
    other_pod = copy.deepcopy(good)
    other_pod["labels"]["pod"] = "checkout-api-7d9f-zz9q1"
    webhook["alerts"] = [good, bad, other_pod]

    response = client.post(URL, json=webhook)
    assert response.status_code == 200  # 个别坏告警不影响整个请求
    results = response.json()["results"]
    assert [r["outcome"] for r in results] == ["accepted", "rejected", "accepted"]
    assert "service" in results[1]["reason"]
    assert len(stored_rows(db_path)) == 2
    assert ingest_counts(client) == {"received": 3, "accepted": 2, "duplicate": 0, "rejected": 1}


# ---------- 请求级错误 ----------

def test_invalid_json_is_400_and_not_counted(client):
    response = client.post(URL, content=b"{not json", headers={"content-type": "application/json"})
    assert response.status_code == 400
    assert client.get("/health").json()["ingest"] == {}


def test_body_without_alerts_is_400(client):
    assert client.post(URL, json={"receiver": "x"}).status_code == 400


@pytest.mark.parametrize("url", ["/alerts/alertmanager", "/alerts/alertmanager?source="])
def test_missing_source_is_422(client, url, webhook):
    assert client.post(url, json=webhook).status_code == 422


# ---------- 落库失败与重试 ----------

def test_storage_failure_is_500_and_retry_is_safe(client, db_path, webhook, monkeypatch):
    second = copy.deepcopy(webhook["alerts"][0])
    second["labels"]["pod"] = "checkout-api-7d9f-zz9q1"
    webhook["alerts"].append(second)

    # 第二条告警落库时数据库出错，只出错一次
    real_save = AlertRepository.save
    calls = {"n": 0}

    def flaky_save(self, alert):
        calls["n"] += 1
        if calls["n"] == 2:
            raise sqlite3.OperationalError("disk I/O error")
        return real_save(self, alert)

    monkeypatch.setattr(AlertRepository, "save", flaky_save)

    assert client.post(URL, json=webhook).status_code == 500  # Alertmanager 会重试

    # 重试整批：第一条已经写入，判为重复；第二条这次写入成功
    retry = client.post(URL, json=webhook)
    assert retry.status_code == 200
    assert [r["outcome"] for r in retry.json()["results"]] == ["duplicate", "accepted"]
    assert len(stored_rows(db_path)) == 2
    assert_conserved(client)


# ---------- generic ----------

GENERIC_FIXTURE = FIXTURE.parent / "generic_alert.json"
GENERIC_URL = "/alerts/generic?source=legacy-monitor"


@pytest.fixture
def generic_item():
    return json.loads(GENERIC_FIXTURE.read_text(encoding="utf-8"))


def test_generic_item_is_accepted_and_stored(client, db_path, generic_item):
    response = client.post(GENERIC_URL, json=generic_item)
    assert response.status_code == 200
    assert response.json() == {"results": [{"index": 0, "outcome": "accepted"}]}
    assert stored_rows(db_path) == [("legacy-monitor", "firing", 1)]


def test_generic_redelivery_is_duplicate(client, db_path, generic_item):
    client.post(GENERIC_URL, json=generic_item)
    retried = {**generic_item, "event_id": "evt-retry-with-new-id"}  # 发送方重试时换了 ID
    assert client.post(GENERIC_URL, json=retried).json()["results"][0]["outcome"] == "duplicate"
    assert stored_rows(db_path) == [("legacy-monitor", "firing", 2)]


def test_generic_batch_with_bad_item(client, generic_item):
    bad = {**generic_item, "priority": "P9"}
    response = client.post(GENERIC_URL, json=[generic_item, bad])
    assert response.status_code == 200
    assert [r["outcome"] for r in response.json()["results"]] == ["accepted", "rejected"]


def test_generic_unrecognizable_body_is_400(client):
    assert client.post(GENERIC_URL, json="just a string").status_code == 400


def test_both_formats_are_counted_per_source(client, webhook, generic_item):
    client.post(URL, json=webhook)
    client.post(GENERIC_URL, json=generic_item)
    client.post(GENERIC_URL, json={**generic_item, "service": ""})
    ingest = client.get("/health").json()["ingest"]
    assert ingest["prom-prod-east"] == {"received": 1, "accepted": 1, "duplicate": 0, "rejected": 0}
    assert ingest["legacy-monitor"] == {"received": 2, "accepted": 1, "duplicate": 0, "rejected": 1}
    assert_conserved(client)


# ---------- /health ----------

def test_health_lists_counters_per_source(client, webhook):
    body = client.get("/health").json()
    assert body["status"] == "ok"
    assert body["ingest"] == {}
    client.post(URL, json=webhook)
    client.post("/alerts/alertmanager?source=prom-prod-west", json=webhook)
    body = client.get("/health").json()
    assert set(body["ingest"]) == {"prom-prod-east", "prom-prod-west"}
    assert body["ingest"]["prom-prod-west"]["accepted"] == 1
    assert_conserved(client)
