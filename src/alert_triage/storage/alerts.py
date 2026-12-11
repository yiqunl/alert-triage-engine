"""告警的落库、判重与接入计数。"""

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from alert_triage.fingerprint.compute import FingerprintResult
from alert_triage.ingest.model import Alert
from alert_triage.storage.sqlite import to_db_time, transaction

SaveOutcome = Literal["accepted", "duplicate"]
COUNTER_NAMES = ("received", "accepted", "duplicate", "rejected")
# 守恒等式（根目录第 16 条）右边的各项，任意时刻每条告警只属于其中一类
CONSERVATION_PARTS = ("rejected", "duplicate", "suppressed", "attached", "pending")


@dataclass(frozen=True)
class StoredAlert:
    """库里的一条告警：告警本身 + 投递统计 + 指纹 + 关联结果。"""

    id: int
    alert: Alert  # alert.received_at 为第一次收到的时间
    delivery_count: int
    last_received_at: datetime
    fingerprint: FingerprintResult
    outcome: str | None  # None = 还没处理；held = 8b 聚合中待定
    incident_id: int | None
    suppress_reason: str | None


class AlertRepository:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def save(self, alert: Alert, fingerprint: FingerprintResult) -> SaveOutcome:
        """保存一条告警，等同于只有这一条的 save_batch。"""
        return self.save_batch(alert.source, [(alert, fingerprint)])[0]

    def save_batch(
        self,
        source: str,
        alerts: list[tuple[Alert, FingerprintResult]],
        rejected: int = 0,
    ) -> list[SaveOutcome]:
        """在一个事务里保存一个接入请求的全部告警，并记下被拒绝的条数（被拒绝的不入库，只计数）。

        - 一个请求一个事务：批的大小由发送方决定，不攒批，平时 1 条就是 1 条一个事务。
          每条单独提交时提交开销是大头，按请求提交在风暴时快约 3 倍（见 design-journal）。
        - 要么全部落库、要么全部不落库：中途出错整个事务回滚（计数也不变），调用方返回 500，
          发送方重试；幂等保证重试安全。
        - 幂等键已存在时判为重复投递，只更新投递统计；同一请求里出现两次的告警，第二次也是重复。
        - 重复投递不改指纹：保留第一次收到时按当时规则算出的结果。
        """
        with transaction(self._conn):
            outcomes = [self._save_one(alert, fp) for alert, fp in alerts]
            accepted = outcomes.count("accepted")
            self._bump(source, "received", len(alerts) + rejected)
            self._bump(source, "accepted", accepted)
            self._bump(source, "duplicate", len(alerts) - accepted)
            self._bump(source, "rejected", rejected)
        return outcomes

    def _save_one(self, alert: Alert, fingerprint: FingerprintResult) -> SaveOutcome:
        """写入一条告警，不提交（由 save_batch 的事务统一提交）。"""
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
        return outcome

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
        后三项按 alerts 表的 outcome 统计。pending 是两类之和（根目录第 16 条）：
        还没处理的（outcome 为空，在队列里）和 8b 聚合中待定的（held）。
        """
        counters = self.counters()
        by_outcome = dict.fromkeys(("attached", "suppressed", "pending"), 0)
        for row in self._conn.execute(
            "SELECT CASE WHEN outcome IS NULL OR outcome = 'held' THEN 'pending' ELSE outcome END AS outcome,"
            " COUNT(*) AS n FROM alerts GROUP BY 1"
        ):
            by_outcome[row["outcome"]] = row["n"]
        return {
            "received": counters["received"],
            "rejected": counters["rejected"],
            "duplicate": counters["duplicate"],
            **by_outcome,
        }

    def suppressed_by_reason(self) -> dict[str, int]:
        """被抑制的告警按原因计数（根目录第 5 条：抑制数始终可见）。"""
        rows = self._conn.execute(
            "SELECT suppress_reason, COUNT(*) AS n FROM alerts WHERE outcome = 'suppressed'"
            " GROUP BY suppress_reason ORDER BY suppress_reason"
        )
        return {row["suppress_reason"]: row["n"] for row in rows}

    # ---------- correlate 用：待定告警与关联结果 ----------

    def pending_fingerprints(self) -> list[str]:
        """有待定告警（还没处理或聚合中）的指纹，按最早一条的先后排序。崩溃恢复时用来重建队列。"""
        rows = self._conn.execute(
            "SELECT fingerprint FROM alerts WHERE outcome IS NULL OR outcome = 'held'"
            " GROUP BY fingerprint ORDER BY MIN(id)"
        )
        return [row["fingerprint"] for row in rows]

    def pending(self, fingerprint: str) -> list[StoredAlert]:
        """某个指纹下还没处理的告警，按收到的先后排序。"""
        return self._by_outcome(fingerprint, "outcome IS NULL")

    def held(self, fingerprint: str) -> list[StoredAlert]:
        """某个指纹下在 8b 聚合中待定的告警，按收到的先后排序。"""
        return self._by_outcome(fingerprint, "outcome = 'held'")

    def _by_outcome(self, fingerprint: str, condition: str) -> list[StoredAlert]:
        rows = self._conn.execute(
            f"SELECT * FROM alerts WHERE fingerprint = ? AND {condition} ORDER BY id", (fingerprint,)
        )
        return [_to_stored(row) for row in rows]

    def hold(self, alert_id: int) -> None:
        """8b：告警留在聚合里待定。只分类这一次，之后的评估直接读 held，不再逐条重新判断。"""
        with transaction(self._conn):
            self._conn.execute("UPDATE alerts SET outcome = 'held' WHERE id = ?", (alert_id,))

    def attach(self, alert_id: int, incident_id: int) -> None:
        with transaction(self._conn):
            self._conn.execute(
                "UPDATE alerts SET outcome = 'attached', incident_id = ? WHERE id = ?",
                (incident_id, alert_id),
            )

    def suppress(self, alert_id: int, reason: str) -> None:
        with transaction(self._conn):
            self._conn.execute(
                "UPDATE alerts SET outcome = 'suppressed', suppress_reason = ? WHERE id = ?",
                (reason, alert_id),
            )

    def occurrence_resolved(self, firing: StoredAlert) -> bool:
        """这条 firing 收到之前，同一次故障的 resolved 是否已经先到了。

        "同一次故障"：同一来源、同一个 label_hash，且 firing 的开始不晚于 resolved 的结束。
        resolved 没有 endsAt 时用它的 startsAt（与 Alert.event_time 一致）。
        "先到"按收到的先后（id）判断：同一批里排在后面的 resolved 是正常顺序，不算。
        限定同一来源：一个来源的 firing 由它自己的 resolved 结束；查询也因此能用上幂等键的
        唯一索引 (source, label_hash, ...)，风暴时不会退化成扫描整个指纹。
        """
        row = self._conn.execute(
            """
            SELECT 1 FROM alerts
             WHERE source = ? AND label_hash = ? AND status = 'resolved'
               AND COALESCE(ends_at, starts_at) >= ? AND id < ?
             LIMIT 1
            """,
            (
                firing.alert.source,
                firing.alert.label_hash,
                to_db_time(firing.alert.starts_at),
                firing.id,
            ),
        ).fetchone()
        return row is not None

    def incident_of_occurrence(self, resolved: StoredAlert) -> int | None:
        """一条 resolved 对应的 firing 所在的事件：同一来源、同一个 label_hash、开始不晚于
        resolved 的结束、已归入事件的 firing 中最近收到的一条。没有则返回 None。
        （同一来源的理由见 occurrence_resolved。）"""
        row = self._conn.execute(
            """
            SELECT incident_id FROM alerts
             WHERE source = ? AND label_hash = ? AND status = 'firing'
               AND outcome = 'attached' AND starts_at <= ?
             ORDER BY id DESC
             LIMIT 1
            """,
            (resolved.alert.source, resolved.alert.label_hash, to_db_time(resolved.alert.event_time)),
        ).fetchone()
        return row["incident_id"] if row else None

    def member_firings(self, incident_id: int, source: str, label_hash: str, since: datetime) -> int:
        """8d：某个成员在 since 之后（不含）收到、已归入这个事件的 firing 条数。

        重发的同一条 firing 在接入时已去重，所以每一条都是一次新的故障，即"抖动了一次"。
        走 alerts_by_incident (incident_id, source, label_hash)，只读这个成员的行。
        """
        row = self._conn.execute(
            """
            SELECT COUNT(*) FROM alerts
             WHERE incident_id = ? AND source = ? AND label_hash = ?
               AND status = 'firing' AND first_received_at > ?
            """,
            (incident_id, source, label_hash, to_db_time(since)),
        ).fetchone()
        return row[0]

    def max_member_firings(self, incident_id: int, since: datetime) -> int:
        """8d：事件里 firing 次数最多的成员，在 since 之后（不含）firing 了几次。
        只在 tick() 检查已标记 flapping 的事件时用（这类事件很少）。"""
        row = self._conn.execute(
            """
            SELECT COALESCE(MAX(n), 0) FROM (
                SELECT COUNT(*) AS n FROM alerts
                 WHERE incident_id = ? AND status = 'firing' AND first_received_at > ?
                 GROUP BY source, label_hash)
            """,
            (incident_id, to_db_time(since)),
        ).fetchone()
        return row[0]

    def active_members(self, incident_id: int) -> int:
        """事件里仍在 firing 的成员数（8c）。

        成员 = 同一来源 + 同一 label_hash。每个成员看最近收到的那条已归入事件的告警：
        是 firing 就还活跃，是 resolved 就已恢复。过时的 firing 在关联时已被抑制、不会归入事件，
        所以按收到的先后判断就够了。
        """
        row = self._conn.execute(
            """
            SELECT COUNT(*) FROM alerts AS a
             WHERE a.incident_id = ? AND a.status = 'firing'
               AND a.id = (SELECT MAX(b.id) FROM alerts AS b
                            WHERE b.incident_id = a.incident_id
                              AND b.source = a.source AND b.label_hash = a.label_hash)
            """,
            (incident_id,),
        ).fetchone()
        return row[0]

    def members(self, incident_id: int) -> list[dict]:
        """事件的成员（同一来源 + 同一 label_hash）：最近一条告警的状态和 labels、告警条数。
        查询接口展示用，也是拆分时选成员的依据。走 alerts_by_incident 部分索引。"""
        rows = self._conn.execute(
            """
            SELECT a.source, a.label_hash, a.status, a.labels, m.alerts
              FROM (SELECT source, label_hash, MAX(id) AS last_id, COUNT(*) AS alerts
                      FROM alerts WHERE incident_id = ? GROUP BY source, label_hash) AS m
              JOIN alerts AS a ON a.id = m.last_id
             ORDER BY a.source, a.label_hash
            """,
            (incident_id,),
        ).fetchall()
        return [{"source": r["source"], "label_hash": r["label_hash"], "status": r["status"],
                 "labels": json.loads(r["labels"]), "alerts": r["alerts"]} for r in rows]

    def incident_summary(self, incident_id: int) -> dict:
        """RCA 草稿用：事件的告警条数、投递次数（含重复投递）、成员数、来源、最早的 startsAt。"""
        row = self._conn.execute(
            """
            SELECT COUNT(*) AS alerts, COALESCE(SUM(delivery_count), 0) AS deliveries,
                   COUNT(DISTINCT source || ' ' || label_hash) AS members,
                   MIN(starts_at) AS first_starts_at
              FROM alerts WHERE incident_id = ?
            """,
            (incident_id,),
        ).fetchone()
        sources = [r[0] for r in self._conn.execute(
            "SELECT DISTINCT source FROM alerts WHERE incident_id = ? ORDER BY source", (incident_id,))]
        return {"alerts": row["alerts"], "deliveries": row["deliveries"], "members": row["members"],
                "sources": sources,
                "first_starts_at": datetime.fromisoformat(row["first_starts_at"]) if row["first_starts_at"] else None}

    def move_members(self, from_incident: int, to_incident: int, members: set[tuple[str, str]]) -> int:
        """拆分：把这些成员已归入 from_incident 的告警改归 to_incident，返回移动的条数。
        守恒不变：告警仍是"归入事件"，只是换了事件。"""
        moved = 0
        with transaction(self._conn):
            for source, label_hash in sorted(members):
                moved += self._conn.execute(
                    "UPDATE alerts SET incident_id = ? WHERE incident_id = ? AND source = ? AND label_hash = ?",
                    (to_incident, from_incident, source, label_hash),
                ).rowcount
        return moved

    def member_incident(self, source: str, label_hash: str) -> int | None:
        """这个成员最近一条已归入的告警所在的事件。拆分后 correlate 据此让成员跟着自己走。
        走幂等键唯一索引的前缀 (source, label_hash)。"""
        row = self._conn.execute(
            "SELECT incident_id FROM alerts WHERE source = ? AND label_hash = ? AND incident_id IS NOT NULL"
            " ORDER BY id DESC LIMIT 1",
            (source, label_hash),
        ).fetchone()
        return row[0] if row else None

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

    def _bump(self, source: str, name: str, amount: int) -> None:
        if amount == 0:
            return
        self._conn.execute(
            """
            INSERT INTO ingest_counters (source, name, value) VALUES (?, ?, ?)
            ON CONFLICT (source, name) DO UPDATE SET value = value + excluded.value
            """,
            (source, name, amount),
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
        id=row["id"],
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
        suppress_reason=row["suppress_reason"],
    )
