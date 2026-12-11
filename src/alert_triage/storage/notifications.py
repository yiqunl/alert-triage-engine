"""通知记录和通知器游标的 repository。所有通知相关的 SQL 都在这里（根目录第 11 条）。"""

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime

from alert_triage.storage.sqlite import to_db_time, transaction


@dataclass(frozen=True)
class NotificationRecord:
    timeline_id: int
    incident_id: int
    at: datetime
    kind: str
    outcome: str                  # sent / suppressed
    teams_version: int
    level: str | None = None
    teams: tuple[str, ...] = ()
    message: str | None = None
    suppress_reason: str | None = None


class NotificationRepository:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def cursor(self) -> int:
        row = self._conn.execute("SELECT last_timeline_id FROM notify_cursor WHERE id = 1").fetchone()
        return row[0] if row else 0

    def advance(self, last_timeline_id: int) -> None:
        with transaction(self._conn):
            self._conn.execute(
                "INSERT INTO notify_cursor (id, last_timeline_id) VALUES (1, ?)"
                " ON CONFLICT (id) DO UPDATE SET last_timeline_id = excluded.last_timeline_id",
                (last_timeline_id,),
            )

    def record(self, n: NotificationRecord) -> None:
        with transaction(self._conn):
            self._conn.execute(
                "INSERT INTO notifications (timeline_id, incident_id, at, kind, outcome, level, teams,"
                " message, suppress_reason, teams_version) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (n.timeline_id, n.incident_id, to_db_time(n.at), n.kind, n.outcome, n.level,
                 json.dumps(list(n.teams)) if n.outcome == "sent" else None,
                 n.message, n.suppress_reason, n.teams_version),
            )

    def notified_teams(self, incident_id: int) -> tuple[str, ...]:
        """这个事件之前通知过的团队（按第一次通知的先后，去重）。"""
        teams: list[str] = []
        for (raw,) in self._conn.execute(
            "SELECT teams FROM notifications WHERE incident_id = ? AND outcome = 'sent' ORDER BY id",
            (incident_id,),
        ):
            teams += [t for t in json.loads(raw) if t not in teams]
        return tuple(teams)

    def sent_by_level(self) -> dict[str, int]:
        rows = self._conn.execute(
            "SELECT level, COUNT(*) FROM notifications WHERE outcome = 'sent' GROUP BY level ORDER BY level")
        return {level: n for level, n in rows}

    def suppressed_by_reason(self) -> dict[str, int]:
        rows = self._conn.execute(
            "SELECT suppress_reason, COUNT(*) FROM notifications WHERE outcome = 'suppressed'"
            " GROUP BY suppress_reason ORDER BY suppress_reason")
        return {reason: n for reason, n in rows}

    def for_incident(self, incident_id: int) -> list[NotificationRecord]:
        return [self._to_record(r) for r in self._conn.execute(
            "SELECT * FROM notifications WHERE incident_id = ? ORDER BY id", (incident_id,))]

    def recent(self, limit: int) -> list[NotificationRecord]:
        """最近的通知决定（发出和抑制），新的在前。演示页面的通知流用。"""
        return [self._to_record(r) for r in self._conn.execute(
            "SELECT * FROM notifications ORDER BY id DESC LIMIT ?", (limit,))]

    def all(self) -> list[NotificationRecord]:
        return [self._to_record(r) for r in self._conn.execute("SELECT * FROM notifications ORDER BY id")]

    @staticmethod
    def _to_record(r: sqlite3.Row) -> NotificationRecord:
        return NotificationRecord(
            timeline_id=r["timeline_id"], incident_id=r["incident_id"], at=datetime.fromisoformat(r["at"]),
            kind=r["kind"], outcome=r["outcome"], teams_version=r["teams_version"], level=r["level"],
            teams=tuple(json.loads(r["teams"])) if r["teams"] else (), message=r["message"],
            suppress_reason=r["suppress_reason"],
        )
