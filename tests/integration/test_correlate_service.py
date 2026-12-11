"""关联接进服务之后：HTTP 接入 -> 提交给引擎 -> 关联成事件；启动恢复；/health 自监控。

后台循环关掉（correlate_interval=None），由测试调用 app.state.runner.step()，
时钟用 FakeClock 显式推进，结果确定，不 sleep。
"""

import json
import sqlite3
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
def db_path(tmp_path):
    return str(tmp_path / "service.db")


def make_client(db_path, clock, **kw):
    return TestClient(create_app(db_path=db_path, clock=clock, correlate_interval=None, **kw))


@pytest.fixture
def client(db_path, clock):
    with make_client(db_path, clock) as c:
        yield c


def step(client):
    """在应用的事件循环线程里跑一片：SQLite 连接属于那个线程，测试线程不能直接用它。"""
    return client.portal.call(client.app.state.runner.step)


def incidents(db_path):
    conn = sqlite3.connect(db_path)
    rows = conn.execute("SELECT service, status, severity FROM incidents ORDER BY id").fetchall()
    conn.close()
    return rows


def health(client):
    return client.get("/health").json()


def test_ingested_alert_becomes_an_incident(client, db_path, item):
    client.post(URL, json=item)
    assert incidents(db_path) == []  # 只进了队列，还没关联
    step(client)
    assert incidents(db_path) == [("payment-db", "open", "P2")]
    conservation = health(client)["conservation"]
    assert (conservation["attached"], conservation["pending"], conservation["balanced"]) == (1, 0, True)


def test_duplicates_and_rejections_are_not_submitted(client, item):
    client.post(URL, json=item)
    step(client)
    client.post(URL, json=[item, {**item, "service": ""}])  # 一条重复投递、一条被拒绝
    assert client.app.state.engine.queue_depth == 0
    conservation = health(client)["conservation"]
    assert conservation == {
        "received": 3, "rejected": 1, "duplicate": 1, "suppressed": 0, "attached": 1, "pending": 0,
        "balanced": True,
    }


def test_queue_age_is_the_correlation_lag(client, clock, item):
    assert health(client)["correlate"]["oldest_queued_seconds"] is None
    client.post(URL, json=item)
    clock.advance(2)
    client.post(URL, json={**item, "service": "orders-db"})
    correlate = health(client)["correlate"]
    assert (correlate["queue_depth"], correlate["oldest_queued_seconds"]) == (2, 2.0)
    step(client)
    assert health(client)["correlate"]["oldest_queued_seconds"] is None


def test_ingest_rate_is_the_average_over_the_last_minute(client, clock, item):
    client.post(URL, json=[item, {**item, "service": "orders-db"}, {**item, "service": ""}])
    assert health(client)["ingest_rate_per_second"] == round(3 / 60, 2)  # 被拒绝的也算接收
    clock.advance(60)
    assert health(client)["ingest_rate_per_second"] == 0


def test_health_shows_suppressed_by_reason_and_held(client, item):
    resolved = {**item, "state": "resolved"}  # 没有对应 firing 的 resolved
    client.post(URL, json=resolved)
    step(client)
    correlate = health(client)["correlate"]
    assert correlate["suppressed_by_reason"] == {"resolved_without_incident": 1}
    assert (correlate["held_fingerprints"], correlate["errors"]) == (0, 0)


def test_startup_recovers_alerts_left_pending(db_path, clock, item):
    with make_client(db_path, clock) as first:
        first.post(URL, json=item)  # 落库、入队，但服务在关联之前停了
    assert incidents(db_path) == []

    with make_client(db_path, clock) as second:
        assert second.app.state.engine.queue_depth == 1  # 启动时已从库里恢复
        step(second)
    assert incidents(db_path) == [("payment-db", "open", "P2")]


def test_a_failing_fingerprint_is_counted_and_others_go_on(client, db_path, item, monkeypatch):
    engine = client.app.state.engine
    real = engine._process

    def flaky(fingerprint, now):
        if flaky.first:
            flaky.first = False
            raise sqlite3.OperationalError("disk I/O error")
        return real(fingerprint, now)

    flaky.first = True
    monkeypatch.setattr(engine, "_process", flaky)
    client.post(URL, json=[item, {**item, "service": "orders-db"}])
    assert step(client) is True    # 第一个指纹出错：这一片停下，还有积压
    step(client)                   # 下一片照常处理第二个
    assert incidents(db_path) == [("orders-db", "open", "P2")]
    correlate = health(client)["correlate"]
    assert correlate["errors"] == 1
    assert health(client)["conservation"]["pending"] == 1  # 出错的那条仍待定，没有丢


def test_background_loop_starts_and_stops_with_the_app(db_path, clock):
    app = create_app(db_path=db_path, clock=clock, correlate_interval=3600)
    with TestClient(app) as c:
        assert c.get("/health").status_code == 200
    # 退出 with 时 lifespan 取消后台任务；能干净退出即说明取消被正确处理


def test_health_shows_notifications_by_level_and_suppressed_by_reason(client, item):
    assert health(client)["notify"] == {"sent_by_level": {}, "suppressed_by_reason": {}}
    client.post(URL, json=item)  # payment-db P2：没有归属的服务 -> 兜底团队，page
    step(client)
    assert health(client)["notify"] == {"sent_by_level": {"page": 1}, "suppressed_by_reason": {}}


def test_notifications_are_written_to_the_output_file(db_path, clock, item, tmp_path):
    output = tmp_path / "notifications.jsonl"
    with make_client(db_path, clock, notifications_path=str(output)) as c:
        c.post(URL, json=item)
        step(c)
    [line] = [json.loads(x) for x in output.read_text(encoding="utf-8").splitlines()]
    assert (line["level"], line["teams"], line["kind"]) == ("page", ["sre"], "opened")
