"""关联引擎：决定每条已落库的告警去哪里——归入事件，还是被抑制。

处理模型（根目录第 9 条，见 correlate/CLAUDE.md）：

- ingest 落库后调用 submit(fingerprint)：进程内队列**按指纹合并**，同一指纹已在队列里时
  只加计数。风暴时队列长度 = 不同指纹的个数，有界。
- drain() 按先进先出处理指纹。处理一个指纹 = 从库里取出它所有待定告警，逐条决定去向；
  **一个指纹一个事务**：事件的变化、时间线、告警的 outcome 一起提交，崩溃时要么都没发生
  （告警仍是待定，重启后重做），要么都完成（不会处理两次）。
- 内存里只有队列，而队列可以从库里重建：recover() 把所有待定告警的指纹重新入队。
- tick() 推进计时（8c 静默期）。完全按库里的时间戳判断，没有内存计时器：
  停机期间到期的事件，重启后第一次 tick() 就补处理。

已实现：8a（第一条 firing 立即开事件）、resolved 的归属、8c 恢复确认。
8b 聚合、8d flapping、二级关联在后面的增量。
"""

from collections import defaultdict
from datetime import datetime

from alert_triage.clock import Clock
from alert_triage.correlate.rules import settings_for
from alert_triage.incidents import model as m
from alert_triage.incidents.service import IncidentService
from alert_triage.rulebase import RuleBook
from alert_triage.storage.alerts import AlertRepository, StoredAlert
from alert_triage.storage.incidents import IncidentRepository
from alert_triage.storage.sqlite import transaction

# 被抑制的原因（alerts.suppress_reason）
RESOLVED_WITHOUT_INCIDENT = "resolved_without_incident"  # resolved 找不到对应的 firing 所在的事件
ALREADY_RESOLVED = "already_resolved"  # firing 到达时，同一次故障的 resolved 已经先到了

MISSING = "<missing>"  # 告警没有 severity 标签时，时间线里记的"原值"


class CorrelationEngine:
    def __init__(self, conn, rulebooks: dict[str, RuleBook], clock: Clock) -> None:
        self._conn = conn
        self._alerts = AlertRepository(conn)
        self._incidents = IncidentService(IncidentRepository(conn))
        self._rulebooks = rulebooks  # 每次处理时读当前规则，重新加载规则后立即生效
        self._clock = clock
        # 指纹 -> 合并进来的提交次数。dict 保持插入顺序，即先进先出。
        # 计数只用于观察（风暴时合并了多少次），处理时以库里的待定告警为准。
        self._queue: dict[str, int] = {}

    # ---------- 队列 ----------

    def submit(self, fingerprint: str) -> None:
        """告警落库后调用。同一指纹已在队列里时只加计数，不重复排队。"""
        self._queue[fingerprint] = self._queue.get(fingerprint, 0) + 1

    @property
    def queue_depth(self) -> int:
        """队列里不同指纹的个数（/health 自监控用）。"""
        return len(self._queue)

    def recover(self) -> int:
        """启动时调用：把库里所有待定告警的指纹重新入队，返回入队的指纹数。"""
        fingerprints = self._alerts.pending_fingerprints()
        for fingerprint in fingerprints:
            self.submit(fingerprint)
        return len(fingerprints)

    def drain(self, max_fingerprints: int | None = None) -> int:
        """处理队列，最多 max_fingerprints 个指纹（None = 全部），返回处理的个数。

        指纹先出队再处理：处理出错时事务已回滚、告警仍是待定，异常照常抛出；
        这个指纹不会卡在队首反复失败，下一次 submit 或重启时的 recover() 会让它重新入队。
        """
        processed = 0
        while self._queue and (max_fingerprints is None or processed < max_fingerprints):
            fingerprint = next(iter(self._queue))
            del self._queue[fingerprint]
            self._process(fingerprint, self._clock.now())
            processed += 1
        return processed

    # ---------- 处理一个指纹 ----------

    def _process(self, fingerprint: str, now: datetime) -> None:
        with transaction(self._conn):
            attached: dict[int, list[StoredAlert]] = defaultdict(list)
            for stored in self._alerts.pending(fingerprint):
                if stored.alert.status == "firing":
                    incident_id = self._firing(stored, now)
                else:
                    incident_id = self._resolved(stored)
                if incident_id is not None:
                    attached[incident_id].append(stored)

            for incident_id, alerts in attached.items():
                incident = self._incidents.get(incident_id)
                # 批量归入只记一条时间线（背压，根目录第 9 条）
                members = len({s.alert.label_hash for s in alerts})
                self._incidents.attach_alerts(incident, count=len(alerts), members=members, now=now)
                self._update_recovery(incident, alerts, now)

    def _update_recovery(self, incident: m.Incident, alerts: list[StoredAlert], now: datetime) -> None:
        """8c：这次归入的告警是否改变了"事件的告警是否全部恢复"。

        - 已恢复（静默计时中）又来了 firing：取消恢复，时间线记一次 flap，不重新通知。
        - 来了 resolved：查一下是否所有成员都已恢复，是就开始静默计时。
        - 同一批里两种都有（先 flap 再恢复）：两步都做，静默期从现在重新计时。
        - 已关闭的事件收到补发的 resolved：什么都不改。
        """
        if incident.status == "resolved":
            return
        statuses = {s.alert.status for s in alerts}
        if "firing" in statuses and incident.recovered_at is not None:
            incident = self._incidents.clear_recovered(incident, now=now)
        if "resolved" in statuses and incident.recovered_at is None:
            if self._alerts.active_members(incident.id) == 0:
                self._incidents.mark_recovered(incident, now=now)

    # ---------- 推进计时 ----------

    def tick(self) -> None:
        """8c：告警全部恢复、静默期已满的事件——没被锁就自动关闭；被锁（已 ack）就提醒人工确认关闭。

        静默期按事件的服务和告警名从关联规则里取（quiet_minutes）。每个事件一个事务。
        """
        now = self._clock.now()
        rules = self._rulebooks["correlate"].rules
        for incident in self._incidents.recovered_unresolved():
            labels = {"service": incident.service, "alertname": incident.alertname}
            if now - incident.recovered_at < settings_for(labels, rules).quiet:
                continue
            with transaction(self._conn):
                if incident.manual_lock:
                    # 被 ack 的事件不自动关闭（Colin 的决定，便于人工 RCA）；每次恢复只提醒一次
                    self._incidents.await_manual_resolve(incident, now=now)
                else:
                    self._incidents.auto_resolve(incident, now=now)

    def _firing(self, stored: StoredAlert, now: datetime) -> int | None:
        alert = stored.alert
        # 乱序：同一次故障的 resolved 已经先到了，这条 firing 已经过时，不开事件（Colin 的决定）
        if self._alerts.occurrence_resolved(stored):
            self._alerts.suppress(stored.id, ALREADY_RESOLVED)
            return None

        settings = settings_for(alert.labels, self._rulebooks["correlate"].rules)
        raw = alert.labels.get("severity")
        severity, recognized = m.normalize_severity(raw)
        match = self._incidents.match_fingerprint(
            stored.fingerprint.fingerprint, now=now, reopen_window=settings.reopen_window
        )

        if match.kind in (m.ACTIVE, m.REOPEN):
            incident = match.incident
            if match.kind == m.REOPEN:
                incident = self._incidents.reopen(incident, now=now)
            # 同一类问题里出现更严重的告警：事件升级（同级或更低时不做任何事）
            self._incidents.escalate(
                incident, severity, reason=f"alert severity {severity}", now=now
            )
        else:  # NEW，或 RECURRENCE（被人工关闭的事件复发：新开事件并互相注明）
            incident = self._incidents.open(
                fingerprint=stored.fingerprint.fingerprint,
                service=alert.labels["service"],
                alertname=alert.labels["alertname"],
                severity=severity,
                fingerprint_rule=(stored.fingerprint.rule_id, stored.fingerprint.rule_version),
                correlate_rule=(settings.rule_id, settings.rule_version),
                recurrence_of=match.incident.id if match.kind == m.RECURRENCE else None,
                raw_severity=None if recognized else (raw if raw is not None else MISSING),
                now=now,
            )

        self._alerts.attach(stored.id, incident.id)
        return incident.id

    def _resolved(self, stored: StoredAlert) -> int | None:
        """resolved 跟着它对应的 firing 走：归入那条 firing 所在的事件（即使事件已关闭）。"""
        incident_id = self._alerts.incident_of_occurrence(stored)
        if incident_id is None:
            self._alerts.suppress(stored.id, RESOLVED_WITHOUT_INCIDENT)
            return None
        self._alerts.attach(stored.id, incident_id)
        return incident_id
