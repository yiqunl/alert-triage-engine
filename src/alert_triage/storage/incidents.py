"""事件与时间线的 repository。所有事件相关的 SQL 都在这里（根目录第 11 条）。

每个写方法都是一个事务：事件的变化和对应的时间线条目要么一起写入，要么都不写。
调用方已经开了外层事务（sqlite.transaction）时，写方法并入外层事务，由外层统一提交。
时间线只提供追加，不提供修改和删除。
"""

import json
import sqlite3
from dataclasses import replace

from alert_triage.incidents.model import Incident, TimelineEntry
from alert_triage.storage.sqlite import from_db_time, to_db_time, transaction

# 开事件后可能变化的字段；其余字段（指纹、规则、opened_at 等）写入后不再修改
_MUTABLE = (
    "status", "severity", "manual_lock", "flapping",
    "acked_at", "resolved_at", "recovered_at", "parent_id",
)


class IncidentRepository:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def create(
        self,
        incident: Incident,
        entry: TimelineEntry,
        original_entry: TimelineEntry | None = None,
    ) -> Incident:
        """新建事件并写第一条时间线，返回带 id 的事件。

        复发时（incident.recurrence_of 有值）同时在原事件的时间线追加 original_entry，
        detail 里补上新事件的 id。两边在同一个事务里，不会只注明一边。
        """
        with transaction(self._conn):
            cursor = self._conn.execute(
                """
                INSERT INTO incidents (
                    fingerprint, service, alertname, status, severity, manual_lock, flapping,
                    opened_at, acked_at, resolved_at, recovered_at,
                    fingerprint_rule_id, fingerprint_rule_version,
                    correlate_rule_id, correlate_rule_version, parent_id, recurrence_of
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    incident.fingerprint, incident.service, incident.alertname,
                    incident.status, incident.severity,
                    int(incident.manual_lock), int(incident.flapping),
                    to_db_time(incident.opened_at), _time(incident.acked_at),
                    _time(incident.resolved_at), _time(incident.recovered_at),
                    incident.fingerprint_rule_id, incident.fingerprint_rule_version,
                    incident.correlate_rule_id, incident.correlate_rule_version,
                    incident.parent_id, incident.recurrence_of,
                ),
            )
            created = replace(incident, id=cursor.lastrowid)
            self._insert_entry(created.id, entry)
            if original_entry is not None:
                linked = replace(original_entry, detail={**original_entry.detail, "incident": created.id})
                self._insert_entry(incident.recurrence_of, linked)
        return created

    def update(self, incident: Incident, entry: TimelineEntry) -> None:
        """保存事件的变化，并追加对应的时间线条目（同一事务）。"""
        with transaction(self._conn):
            self._conn.execute(
                f"UPDATE incidents SET {', '.join(f'{c} = ?' for c in _MUTABLE)} WHERE id = ?",
                (
                    incident.status, incident.severity,
                    int(incident.manual_lock), int(incident.flapping),
                    _time(incident.acked_at), _time(incident.resolved_at),
                    _time(incident.recovered_at), incident.parent_id,
                    incident.id,
                ),
            )
            self._insert_entry(incident.id, entry)

    def append(self, incident_id: int, entry: TimelineEntry) -> None:
        """只追加时间线，不改事件（例如归入告警）。"""
        with transaction(self._conn):
            self._insert_entry(incident_id, entry)

    def latest_for_fingerprint(self, fingerprint: str) -> Incident | None:
        """同一指纹可能有多个事件（复发、拆分）：优先取未关闭的，其次取最新的。"""
        row = self._conn.execute(
            """
            SELECT * FROM incidents WHERE fingerprint = ?
            ORDER BY status = 'resolved', id DESC
            LIMIT 1
            """,
            (fingerprint,),
        ).fetchone()
        return _to_incident(row) if row else None

    def recovered_unresolved(self) -> list[Incident]:
        """告警已全部恢复、还没关闭的事件（8c 静默计时中）。tick() 据此判断静默期是否已满。"""
        rows = self._conn.execute(
            "SELECT * FROM incidents WHERE recovered_at IS NOT NULL AND status != 'resolved' ORDER BY id"
        )
        return [_to_incident(row) for row in rows]

    def flapping(self) -> list[Incident]:
        """已标记 flapping 的事件（含已关闭的）。tick() 据此判断是否取消标记、是否该提醒。"""
        rows = self._conn.execute("SELECT * FROM incidents WHERE flapping = 1 ORDER BY id")
        return [_to_incident(row) for row in rows]

    def get(self, incident_id: int) -> Incident | None:
        row = self._conn.execute("SELECT * FROM incidents WHERE id = ?", (incident_id,)).fetchone()
        return _to_incident(row) if row else None

    def timeline(self, incident_id: int) -> list[TimelineEntry]:
        rows = self._conn.execute(
            "SELECT at, kind, actor, detail FROM incident_timeline WHERE incident_id = ? ORDER BY id",
            (incident_id,),
        ).fetchall()
        return [
            TimelineEntry(
                at=from_db_time(r["at"]), kind=r["kind"], actor=r["actor"], detail=json.loads(r["detail"])
            )
            for r in rows
        ]

    def _insert_entry(self, incident_id: int, entry: TimelineEntry) -> None:
        self._conn.execute(
            "INSERT INTO incident_timeline (incident_id, at, kind, actor, detail) VALUES (?, ?, ?, ?, ?)",
            (
                incident_id, to_db_time(entry.at), entry.kind, entry.actor,
                json.dumps(entry.detail, sort_keys=True, ensure_ascii=False),
            ),
        )


def _time(value):
    return to_db_time(value) if value else None


def _to_incident(row: sqlite3.Row) -> Incident:
    return Incident(
        id=row["id"],
        fingerprint=row["fingerprint"],
        service=row["service"],
        alertname=row["alertname"],
        status=row["status"],
        severity=row["severity"],
        manual_lock=bool(row["manual_lock"]),
        flapping=bool(row["flapping"]),
        opened_at=from_db_time(row["opened_at"]),
        acked_at=from_db_time(row["acked_at"]),
        resolved_at=from_db_time(row["resolved_at"]),
        recovered_at=from_db_time(row["recovered_at"]),
        fingerprint_rule_id=row["fingerprint_rule_id"],
        fingerprint_rule_version=row["fingerprint_rule_version"],
        correlate_rule_id=row["correlate_rule_id"],
        correlate_rule_version=row["correlate_rule_version"],
        parent_id=row["parent_id"],
        recurrence_of=row["recurrence_of"],
    )
