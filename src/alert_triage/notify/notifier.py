"""通知器：把事件时间线当发件箱，按顺序读新条目、做路由决定、记录结果。

- 游标记在库里（notify_cursor），和这一批的通知记录在**同一个事务**里推进：
  崩溃时要么这一批都没发生（重启后重做），要么都完成（不会通知两次）。
- 只记录"发出"和"抑制"两种决定；不需要通知的条目只推进游标。
- 事务提交之后，把发出的通知追加到 JSONL 文件（配置了路径时）并打日志：这就是"模拟发送"。
  表是真相；文件和日志是输出。提交后、写文件前崩溃，文件会少几行，表里不会少。
- 和关联跑在同一个线程（runner.step 里，drain、tick 之后），共用同一个连接。
"""

import json
import logging
from pathlib import Path

from alert_triage.clock import Clock
from alert_triage.incidents import model as m
from alert_triage.notify.route import Notify, Suppress, route
from alert_triage.notify.teams import RuleBook as TeamsRuleBook
from alert_triage.storage.incidents import IncidentRepository
from alert_triage.storage.notifications import NotificationRecord, NotificationRepository
from alert_triage.storage.sqlite import transaction

BATCH = 500  # 每次最多处理的时间线条目数，之后让出事件循环

log = logging.getLogger(__name__)


class Notifier:
    def __init__(self, conn, teams: TeamsRuleBook, clock: Clock, output_path: str | None = None) -> None:
        self._conn = conn
        self._incidents = IncidentRepository(conn)
        self._notifications = NotificationRepository(conn)
        self._teams = teams
        self._clock = clock
        self._output = Path(output_path) if output_path else None

    def run(self) -> bool:
        """处理一批新的时间线条目。返回是否还有没处理完的。"""
        batch = self._incidents.timeline_after(self._notifications.cursor(), BATCH)
        if not batch:
            return False
        teams = self._teams.teams  # 这一批用同一份团队归属
        now = self._clock.now()
        sent: list[NotificationRecord] = []
        with transaction(self._conn):
            for timeline_id, incident_id, entry in batch:
                incident = self._incidents.get(incident_id)
                decision = route(
                    entry, incident, teams,
                    acked_by=self._acked_by(incident_id) if entry.kind == m.AWAITING_MANUAL_RESOLVE else None,
                    notified=self._notifications.notified_teams(incident_id) if entry.kind == m.RESOLVED else (),
                )
                if decision is None:
                    continue
                record = NotificationRecord(
                    timeline_id=timeline_id, incident_id=incident_id, at=now, kind=entry.kind,
                    teams_version=teams.version,
                    **({"outcome": "sent", "level": decision.level, "teams": decision.teams,
                        "message": decision.message} if isinstance(decision, Notify)
                       else {"outcome": "suppressed", "suppress_reason": decision.reason}),
                )
                self._notifications.record(record)
                if isinstance(decision, Notify):
                    sent.append(record)
            self._notifications.advance(batch[-1][0])
        self._emit(sent)
        return len(batch) == BATCH

    def _acked_by(self, incident_id: int) -> str | None:
        acks = [e.actor for e in self._incidents.timeline(incident_id) if e.kind == m.ACKED]
        return acks[-1] if acks else None

    def _emit(self, sent: list[NotificationRecord]) -> None:
        lines = []
        for n in sent:
            log.info("notify %s -> %s: %s", n.level, ",".join(n.teams), n.message)
            lines.append(json.dumps({"at": n.at.isoformat(), "incident": f"INC-{n.incident_id}",
                                     "level": n.level, "teams": list(n.teams), "kind": n.kind,
                                     "message": n.message}))
        if self._output and lines:
            with self._output.open("a", encoding="utf-8") as f:
                f.write("".join(line + "\n" for line in lines))
