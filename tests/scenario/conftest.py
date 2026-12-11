"""场景测试的公共部分：起一个真实的应用（真实规则文件、临时库、假时钟），用 Replayer 回放场景。"""

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from alert_triage.app import create_app
from alert_triage.clock import FakeClock
from alert_triage.generators.replay import Replayer

START = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)


class Harness:
    def __init__(self, client: TestClient, clock: FakeClock, db_path: str) -> None:
        self.client = client
        self.clock = clock
        self.db_path = db_path
        self.replayer = Replayer(
            post=lambda path, body: client.post(path, json=body).status_code,
            # SQLite 连接属于应用的事件循环线程，关联必须在那个线程里跑
            correlate=lambda: client.portal.call(client.app.state.runner.step),
            clock=clock,
            start=START,
        )

    def health(self) -> dict:
        return self.client.get("/health").json()

    def incidents(self) -> list[sqlite3.Row]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM incidents ORDER BY id").fetchall()
        conn.close()
        return rows

    def sent(self) -> list[tuple[int, str, str, tuple[str, ...]]]:
        """发出的通知：(事件 id, 触发的时间线类别, 级别, 团队)。"""
        conn = sqlite3.connect(self.db_path)
        rows = conn.execute(
            "SELECT incident_id, kind, level, teams FROM notifications WHERE outcome = 'sent' ORDER BY id"
        ).fetchall()
        conn.close()
        return [(i, kind, level, tuple(json.loads(teams))) for i, kind, level, teams in rows]

    def pages(self) -> list[int]:
        """被 page 的事件 id。"""
        return [incident for incident, _, level, _ in self.sent() if level == "page"]

    def timeline(self, incident_id: int) -> list[str]:
        return [kind for _, kind in self.timeline_at(incident_id)]

    def timeline_at(self, incident_id: int) -> list[tuple[timedelta, str]]:
        """时间线：(相对场景开始的时间, 类别)。"""
        conn = sqlite3.connect(self.db_path)
        rows = conn.execute(
            "SELECT at, kind FROM incident_timeline WHERE incident_id = ? ORDER BY id", (incident_id,)
        ).fetchall()
        conn.close()
        return [(datetime.fromisoformat(at) - START, kind) for at, kind in rows]


@pytest.fixture
def harness(tmp_path):
    clock = FakeClock(START)
    db_path = str(tmp_path / "scenario.db")
    # 规则文件用仓库里真实的那几份（默认路径），场景测的就是交付的配置
    app = create_app(db_path=db_path, clock=clock, correlate_interval=None)
    with TestClient(app) as client:
        yield Harness(client, clock, db_path)
