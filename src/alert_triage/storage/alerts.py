"""告警的落库、判重与接入计数。"""

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from alert_triage.fingerprint.compute import FingerprintResult
from alert_triage.ingest.model import Alert
from alert_triage.storage.sqlite import to_db_time

SaveOutcome = Literal["accepted", "duplicate"]
COUNTER_NAMES = ("received", "accepted", "duplicate", "rejected")
# 守恒等式（根目录第 16 条）右边的各项，任意时刻每条告警只属于其中一类
CONSERVATION_PARTS = ("rejected", "duplicate", "suppressed", "attached", "pending")


@dataclass(frozen=True)
class StoredAlert:
    """库里的一条告警：告警本身 + 投递统计 + 指纹 + 关联结果。"""

    alert: Alert  # alert.received_at 为第一次收到的时间
    delivery_count: int
    last_received_at: datetime
    fingerprint: FingerprintResult
    outcome: str | None  # None = 待定
    incident_id: int | None


class AlertRepository:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def save(self, alert: Alert, fingerprint: FingerprintResult) -> SaveOutcome:
        """保存一条告警及其关联指纹。幂等键已存在时判为重复投递，只更新投递统计。

        重复投递不改指纹：保留第一次收到时按当时规则算出的结果，即使规则中途重新加载过。
        告警和计数在同一个事务里写入，两者不会出现不一致。
        """
        with self._conn:
            try:
                self._conn.execute(
                    """
                    INSERT INTO alerts (
                        source, label_hash, starts_at, status, ends_at,
                        labels, annotations, quality_flags, source_ref,
                        first_received_at, last_received_at, delivery_count,
                        fingerprint, fingerprint_rule_id, fingerprint_rule_version
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                    """,
                    (
                        alert.source,
                        alert.label_hash,
                        to_db_time(alert.starts_at),
                        alert.status,
                        to_db_time(alert.ends_at) if alert.ends_at else None,
                        json.dumps(alert.labels, sort_keys=True),
                        json.dumps(alert.annotations, sort_keys=True),
                        json.dumps(list(alert.quality_flags)),
                        alert.source_ref,
                        to_db_time(alert.received_at),
                        to_db_time(alert.received_at),
                        fingerprint.fingerprint,
                        fingerprint.rule_id,
                        fingerprint.rule_version,
                    ),
                )
                outcome: SaveOutcome = "accepted"
            except sqlite3.IntegrityError:
                # 撞上幂等键：重复投递。last_received_at 用 MAX，乱序到达也不会倒退。
                self._conn.execute(
                    """
                    UPDATE alerts
                       SET delivery_count   = delivery_count + 1,
                           last_received_at = MAX(last_received_at, ?)
                     WHERE source = ? AND label_hash = ? AND starts_at = ? AND status = ?
                    """,
                    (
                        to_db_time(alert.received_at),
                        alert.source,
                        alert.label_hash,
                        to_db_time(alert.starts_at),
                        alert.status,
                    ),
                )
                outcome = "duplicate"
            self._bump(alert.source, "received")
            self._bump(alert.source, outcome)
        return outcome

    def record_rejection(self, source: str) -> None:
        """记录一条被拒绝的告警。被拒绝的告警不入库，只计数。"""
        with self._conn:
            self._bump(source, "received")
            self._bump(source, "rejected")

    def counters(self, source: str | None = None) -> dict[str, int]:
        """接入计数。指定 source 时只统计该来源，否则汇总所有来源。"""
        query = "SELECT name, SUM(value) AS total FROM ingest_counters"
        params: tuple[str, ...] = ()
        if source is not None:
            query += " WHERE source = ?"
            params = (source,)
        query += " GROUP BY name"
        result = dict.fromkeys(COUNTER_NAMES, 0)
        for row in self._conn.execute(query, params):
            result[row["name"]] = row["total"]
        return result

    def counters_by_source(self) -> dict[str, dict[str, int]]:
        """每个来源各自的接入计数。"""
        result: dict[str, dict[str, int]] = {}
        for row in self._conn.execute(
            "SELECT source, name, value FROM ingest_counters ORDER BY source"
        ):
            result.setdefault(row["source"], dict.fromkeys(COUNTER_NAMES, 0))
            result[row["source"]][row["name"]] = row["value"]
        return result

    def conservation(self) -> dict[str, int]:
        """守恒等式的各项（根目录第 16 条），所有来源汇总。

        received = rejected + duplicate + suppressed + attached + pending。
        前三项来自接入计数（被拒绝和重复投递不会成为 alerts 里的新行），
        后三项按 alerts 表的 outcome 统计，pending 即 outcome 为空。
        """
        counters = self.counters()
        by_outcome = dict.fromkeys(("attached", "suppressed", "pending"), 0)
        for row in self._conn.execute(
            "SELECT COALESCE(outcome, 'pending') AS outcome, COUNT(*) AS n FROM alerts GROUP BY 1"
        ):
            by_outcome[row["outcome"]] = row["n"]
        return {
            "received": counters["received"],
            "rejected": counters["rejected"],
            "duplicate": counters["duplicate"],
            **by_outcome,
        }

    def get(
        self, source: str, label_hash: str, starts_at: datetime, status: str
    ) -> StoredAlert | None:
        """按幂等键读取一条告警。"""
        row = self._conn.execute(
            """
            SELECT * FROM alerts
             WHERE source = ? AND label_hash = ? AND starts_at = ? AND status = ?
            """,
            (source, label_hash, to_db_time(starts_at), status),
        ).fetchone()
        return _to_stored(row) if row else None

    def _bump(self, source: str, name: str) -> None:
        self._conn.execute(
            """
            INSERT INTO ingest_counters (source, name, value) VALUES (?, ?, 1)
            ON CONFLICT (source, name) DO UPDATE SET value = value + 1
            """,
            (source, name),
        )


def _to_stored(row: sqlite3.Row) -> StoredAlert:
    alert = Alert(
        status=row["status"],
        labels=json.loads(row["labels"]),
        annotations=json.loads(row["annotations"]),
        starts_at=datetime.fromisoformat(row["starts_at"]),
        ends_at=datetime.fromisoformat(row["ends_at"]) if row["ends_at"] else None,
        source=row["source"],
        label_hash=row["label_hash"],
        received_at=datetime.fromisoformat(row["first_received_at"]),
        quality_flags=tuple(json.loads(row["quality_flags"])),
        source_ref=row["source_ref"],
    )
    return StoredAlert(
        alert=alert,
        delivery_count=row["delivery_count"],
        last_received_at=datetime.fromisoformat(row["last_received_at"]),
        fingerprint=FingerprintResult(
            fingerprint=row["fingerprint"],
            rule_id=row["fingerprint_rule_id"],
            rule_version=row["fingerprint_rule_version"],
        ),
        outcome=row["outcome"],
        incident_id=row["incident_id"],
    )
