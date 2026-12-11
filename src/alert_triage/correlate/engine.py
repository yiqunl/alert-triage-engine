"""关联引擎：决定每条已落库的告警去哪里——归入事件，还是被抑制。

处理模型（根目录第 9 条，见 correlate/CLAUDE.md）：

- ingest 落库后调用 submit(fingerprint)：进程内队列**按指纹合并**，同一指纹已在队列里时
  只加计数。风暴时队列长度 = 不同指纹的个数，有界。
- drain() 按先进先出处理指纹。处理一个指纹 = 从库里取出它所有待定告警，逐条决定去向；
  **一个指纹一个事务**：事件的变化、时间线、告警的 outcome 一起提交，崩溃时要么都没发生
  （告警仍是待定，重启后重做），要么都完成（不会处理两次）。
- 内存里只有队列，而队列可以从库里重建：recover() 把所有待定告警的指纹重新入队。
- tick() 推进计时（8b hold、8c 静默期、8d flapping 的取消与提醒）。完全按库里的时间戳判断，
  没有内存计时器：停机期间到期的，重启后第一次 tick() 就补处理。

已实现：8a（第一条 firing 立即开事件）、8b 聚合阈值、resolved 的归属、8c 恢复确认、
8d flapping 标记、二级关联（按依赖图挂父子，不做 re-root）。
"""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta

from alert_triage.clock import Clock
from alert_triage.correlate.rules import CorrelateSettings, settings_for
from alert_triage.incidents import model as m
from alert_triage.incidents.service import IncidentService
from alert_triage.rulebase import RuleBook
from alert_triage.storage.alerts import AlertRepository, StoredAlert
from alert_triage.storage.incidents import IncidentRepository
from alert_triage.storage.sqlite import transaction

# 被抑制的原因（alerts.suppress_reason）
RESOLVED_WITHOUT_INCIDENT = "resolved_without_incident"  # resolved 找不到对应的 firing 所在的事件
ALREADY_RESOLVED = "already_resolved"  # firing 到达时，同一次故障的 resolved 已经先到了
AGGREGATED_RECOVERED = "aggregated_recovered"  # 8b 聚合中待定的成员恢复了，最终没开事件

HELD = object()  # 8b：告警留在聚合里待定（outcome = held）

MISSING = "<missing>"  # 告警没有 severity 标签时，时间线里记的"原值"


@dataclass
class _Queued:
    """队列里的一项：第一次提交的时间（算关联延迟），以及合并进来的提交次数。"""

    since: datetime
    submits: int = 0


class CorrelationEngine:
    def __init__(self, conn, rulebooks: dict[str, RuleBook], clock: Clock) -> None:
        self._conn = conn
        self._alerts = AlertRepository(conn)
        self._incidents = IncidentService(IncidentRepository(conn))
        self._rulebooks = rulebooks  # 每次处理时读当前规则，重新加载规则后立即生效
        self._clock = clock
        # 指纹 -> 队列项（第一次提交的时间、合并进来的提交次数，根目录第 9 条的"每个指纹一个计数器"）。
        # dict 保持插入顺序，即先进先出，第一项就是等得最久的。
        # 计数只用于观察（风暴时合并了多少次），处理时以库里的待定告警为准。
        self._queue: dict[str, _Queued] = {}
        # 8b：还有告警在聚合里待定的指纹，tick() 重新评估它们（hold 是否到期）。
        # 能从库里重建：recover() 把所有待定告警的指纹重新入队，drain 之后这个集合就恢复了。
        self._held: set[str] = set()

    # ---------- 队列 ----------

    def submit(self, fingerprint: str) -> None:
        """告警落库后调用。同一指纹已在队列里时只加计数，不重复排队，保留第一次提交的时间。"""
        entry = self._queue.setdefault(fingerprint, _Queued(since=self._clock.now()))
        entry.submits += 1

    @property
    def queue_depth(self) -> int:
        """队列里不同指纹的个数（/health 自监控用）。"""
        return len(self._queue)

    @property
    def held_fingerprints(self) -> int:
        """还有告警在 8b 聚合里待定的指纹个数（/health 自监控用）。"""
        return len(self._held)

    def oldest_queued_age(self) -> timedelta | None:
        """队列里等得最久的一项已经等了多久——关联延迟（根目录第 15 条）。队列为空返回 None。

        风暴时它会上升：这正是背压在起作用，接入照常、关联晚一点。
        """
        if not self._queue:
            return None
        return self._clock.now() - next(iter(self._queue.values())).since

    def forget(self) -> None:
        """丢掉内存里的队列和待定指纹。只在演示的"清空数据"之后调用：库已经清空，
        内存里的状态必须跟着清空，否则 drain 会去找已经不存在的告警。"""
        self._queue.clear()
        self._held.clear()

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
            pending = self._alerts.pending(fingerprint)
            held = self._alerts.held(fingerprint)  # 之前已经在聚合里待定的，不再逐条重新判断
            if not pending and not held:
                self._held.discard(fingerprint)
                return
            # 指纹总包含 service 和 alertname，同一指纹的告警选中的关联规则相同
            settings = settings_for((pending or held)[0].alert.labels, self._rulebooks["correlate"].rules)
            attached: dict[int, list[StoredAlert]] = defaultdict(list)
            for stored in pending:
                if stored.alert.status == "firing":
                    result = self._firing(stored, settings, now)
                else:
                    result = self._resolved(stored, settings)
                if result is HELD:
                    self._alerts.hold(stored.id)
                    held.append(stored)
                elif result is not None:
                    attached[result].append(stored)

            still_held = bool(held) and self._aggregate(sorted(held, key=lambda s: s.id), settings, now, attached)
            if still_held:
                self._held.add(fingerprint)
            else:
                self._held.discard(fingerprint)

            for incident_id, alerts in attached.items():
                incident = self._incidents.get(incident_id)
                # 批量归入只记一条时间线（背压，根目录第 9 条）
                members = len({(s.alert.source, s.alert.label_hash) for s in alerts})
                self._incidents.attach_alerts(incident, count=len(alerts), members=members, now=now)
                firing = [s for s in alerts if s.alert.status == "firing"]
                if settings.aggregation and firing:
                    incident = self._escalate_by_members(incident, settings, now)
                if settings.flapping and firing:
                    incident = self._mark_flapping(incident, firing, settings, now)
                self._update_recovery(incident, alerts, now)

    # ---------- 8b 聚合阈值 ----------

    def _aggregate(
        self, held: list[StoredAlert], settings: CorrelateSettings, now: datetime,
        attached: dict[int, list[StoredAlert]],
    ) -> bool:
        """8b：这个指纹在聚合里待定的告警，决定开事件、继续待定，还是抑制。返回是否还有告警待定。

        成员 = 同一来源 + 同一 label_hash，按它最近收到的待定告警判断是否仍在 firing（与 8c 相同）。
        - 成员只有 resolved、没有 firing：和不聚合时一样，抑制为 resolved_without_incident。
        - 成员已恢复：它的待定告警全部抑制为 aggregated_recovered（没开事件，计数可见）。
        - 成员恢复后又 firing：之前已恢复的那几次同样抑制，只留下这一次。这样每个成员通常只有
          一条待定告警，每次评估的代价和成员数成正比，不随抖动次数累积。
        - 仍在 firing 的成员数达到 min_members：开事件（threshold），严重度取告警本身和阶梯中较高的。
        - 没达到，但有成员持续 firing 满 hold_minutes：按告警本身级别开事件（hold，走工单）。
        - 都没有：继续待定，等下一批告警或 tick()。
        开事件时只归入仍在 firing 的成员的告警。
        """
        members: dict[tuple[str, str], list[StoredAlert]] = defaultdict(list)
        for stored in held:
            members[(stored.alert.source, stored.alert.label_hash)].append(stored)

        firing: dict[tuple[str, str], list[StoredAlert]] = {}
        for key, alerts in members.items():
            if all(s.alert.status == "resolved" for s in alerts):
                recovered, reason = alerts, RESOLVED_WITHOUT_INCIDENT
            else:
                # 最后一条 resolved 之前的都已恢复；之后的（如果有）是这个成员当前这一次 firing
                last_resolved = max((i for i, s in enumerate(alerts) if s.alert.status == "resolved"), default=-1)
                recovered, reason = alerts[:last_resolved + 1], AGGREGATED_RECOVERED
                if alerts[last_resolved + 1:]:
                    firing[key] = alerts[last_resolved + 1:]
            for stored in recovered:
                self._alerts.suppress(stored.id, reason)
        if not firing:
            return False

        aggregation = settings.aggregation
        if len(firing) >= aggregation.min_members:
            trigger = "threshold"
        elif any(now - alerts[0].alert.received_at >= aggregation.hold for alerts in firing.values()):
            # 成员这一次持续 firing 从第一条的收到时间算起（活跃看处理时间，根目录第 10 条）
            trigger = "hold"
        else:
            return True

        # 用最严重的那条告警开事件（标签、原始 severity 记进时间线）；阶梯更高时取阶梯的级别
        def alert_severity(stored: StoredAlert) -> str:
            return m.normalize_severity(stored.alert.labels.get("severity"))[0]

        representative = max((alerts[-1] for alerts in firing.values()),
                             key=lambda s: m.SEVERITY_ORDER.index(alert_severity(s)))
        severity = alert_severity(representative)
        ladder = aggregation.severity_for(len(firing)) if trigger == "threshold" else None
        if ladder and m.SEVERITY_ORDER.index(ladder) > m.SEVERITY_ORDER.index(severity):
            severity = ladder
        incident = self._open_or_reopen(
            representative, settings, severity, now,
            aggregation={"trigger": trigger, "members": len(firing)},
        )
        for alerts in firing.values():
            for stored in alerts:
                self._alerts.attach(stored.id, incident.id)
                attached[incident.id].append(stored)
        return False

    def _escalate_by_members(self, incident: m.Incident, settings: CorrelateSettings, now: datetime) -> m.Incident:
        """8b：归入新的 firing 后，按事件里同时 firing 的成员数走阶梯升级（只升不降）。"""
        if incident.status == "resolved":
            return incident
        members = self._alerts.active_members(incident.id)
        severity = settings.aggregation.severity_for(members)
        if severity is None:
            return incident
        return self._incidents.escalate(incident, severity, reason=f"{members} members firing", now=now)

    # ---------- 8d flapping ----------

    def _mark_flapping(
        self, incident: m.Incident, firing: list[StoredAlert], settings: CorrelateSettings, now: datetime
    ) -> m.Incident:
        """8d：这批归入的 firing 里，某个成员在窗口内 firing 满 flap_threshold 次 -> 标记 flapping。

        只数这批涉及的成员（走 alerts_by_incident 索引）。事件重开后仍是同一个事件，计数跨重开累计。
        已标记的事件不再数，也不重复记时间线。
        """
        if incident.flapping:
            return incident
        since = now - settings.flapping.window
        for source, label_hash in {(s.alert.source, s.alert.label_hash) for s in firing}:
            firings = self._alerts.member_firings(incident.id, source, label_hash, since)
            if firings >= settings.flapping.threshold:
                return self._incidents.set_flapping(
                    incident, True, now=now,
                    detail={"source": source, "label_hash": label_hash, "firings": firings},
                )
        return incident

    def _tick_flapping(self, now: datetime) -> None:
        """8d：已标记 flapping 的事件——
        - 最近一个窗口内没有任何成员 firing 超过 1 次（不再抖动）：取消标记。
          标记要 flap_threshold 次、取消要降到 1 次，中间的缓冲避免在阈值附近反复标记、取消。
        - 规则里已关闭 flapping 检测：同样取消。
        - 还在抖动、标记已满 flap_expire_minutes：提醒一次（每次标记一次，根目录第 5 条）。
        """
        rules = self._rulebooks["correlate"].rules
        for incident in self._incidents.flapping_incidents():
            labels = {"service": incident.service, "alertname": incident.alertname}
            flapping = settings_for(labels, rules).flapping
            with transaction(self._conn):
                if flapping is None or self._alerts.max_member_firings(incident.id, now - flapping.window) <= 1:
                    self._incidents.set_flapping(incident, False, now=now)
                    continue
                marked_at = self._incidents.flapping_marked_at(incident)
                if now - marked_at >= flapping.expire:
                    firings = self._alerts.max_member_firings(incident.id, marked_at)
                    self._incidents.remind_flapping(incident, firings=firings, now=now)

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
        """推进计时：
        - 8b：重新评估还有告警在聚合里待定、且不在队列里的指纹（hold 是否到期）。
          在队列里的由 drain() 处理，这里不重复。每个指纹一个事务。
        - 8c：告警全部恢复、静默期已满的事件——没被锁就自动关闭；被锁（已 ack）就提醒人工确认关闭。
          静默期按事件的服务和告警名从关联规则里取（quiet_minutes）。每个事件一个事务。
          还有未关闭子事件的父事件先不关（根目录第 7 条）。
        - 8d：已标记 flapping 的事件，取消标记或到期提醒（见 _tick_flapping）。
        """
        now = self._clock.now()
        for fingerprint in sorted(self._held - self._queue.keys()):
            self._process(fingerprint, now)
        self._tick_flapping(now)

        rules = self._rulebooks["correlate"].rules
        for incident in self._incidents.recovered_unresolved():
            labels = {"service": incident.service, "alertname": incident.alertname}
            if now - incident.recovered_at < settings_for(labels, rules).quiet:
                continue
            # 父事件等子事件全部关闭后再关（根目录第 7 条）；子事件关闭后的下一次 tick() 再判断
            if self._incidents.unresolved_children(incident):
                continue
            with transaction(self._conn):
                if incident.manual_lock:
                    # 被 ack 的事件不自动关闭（Colin 的决定，便于人工 RCA）；每次恢复只提醒一次
                    self._incidents.await_manual_resolve(incident, now=now)
                else:
                    self._incidents.auto_resolve(incident, now=now)

    def _firing(self, stored: StoredAlert, settings: CorrelateSettings, now: datetime) -> object:
        """返回归入的事件 id；被抑制返回 None；留在聚合里待定返回 HELD。"""
        # 乱序：同一次故障的 resolved 已经先到了，这条 firing 已经过时，不开事件（Colin 的决定）
        if self._alerts.occurrence_resolved(stored):
            self._alerts.suppress(stored.id, ALREADY_RESOLVED)
            return None
        # 8b 只决定什么时候开（或重开）事件：已有活跃事件就直接归入
        if settings.aggregation and not self._has_active_incident(stored, settings, now):
            return HELD
        severity, _ = m.normalize_severity(stored.alert.labels.get("severity"))
        incident = self._open_or_reopen(stored, settings, severity, now)
        self._alerts.attach(stored.id, incident.id)
        return incident.id

    def _has_active_incident(self, stored: StoredAlert, settings: CorrelateSettings, now: datetime) -> bool:
        match = self._incidents.match_fingerprint(
            stored.fingerprint.fingerprint, now=now, reopen_window=settings.reopen_window
        )
        return match.kind == m.ACTIVE

    def _open_or_reopen(
        self, stored: StoredAlert, settings: CorrelateSettings, severity: str, now: datetime,
        aggregation: dict | None = None,
    ) -> m.Incident:
        """按 match_fingerprint 的结果归入、重开或新开事件，返回事件。

        severity 是这批告警要求的严重度：归入或重开时，更严重就升级事件（只升不降）。
        """
        alert = stored.alert
        match = self._incidents.match_fingerprint(
            stored.fingerprint.fingerprint, now=now, reopen_window=settings.reopen_window
        )
        if match.kind in (m.ACTIVE, m.REOPEN):
            incident = match.incident
            if match.candidates:
                incident = self._split_member_incident(stored, match)
            if match.kind == m.REOPEN:
                incident = self._incidents.reopen(incident, now=now)
            reason = f"alert severity {severity}"
            if aggregation:
                reason = f"aggregation {aggregation['trigger']}: {aggregation['members']} members firing"
            return self._incidents.escalate(incident, severity, reason=reason, now=now)

        # NEW，或 RECURRENCE（被人工关闭的事件复发：新开事件并互相注明）。
        # 重开（REOPEN）的事件保留原来的父子关系，只有新开的事件才做二级关联。
        raw = alert.labels.get("severity")
        _, recognized = m.normalize_severity(raw)
        incident = self._incidents.open(
            fingerprint=stored.fingerprint.fingerprint,
            service=alert.labels["service"],
            alertname=alert.labels["alertname"],
            severity=severity,
            fingerprint_rule=(stored.fingerprint.rule_id, stored.fingerprint.rule_version),
            correlate_rule=(settings.rule_id, settings.rule_version),
            recurrence_of=match.incident.id if match.kind == m.RECURRENCE else None,
            raw_severity=None if recognized else (raw if raw is not None else MISSING),
            aggregation=aggregation,
            now=now,
        )
        return self._link_cascade(incident, now)

    def _split_member_incident(self, stored: StoredAlert, match: m.FingerprintMatch) -> m.Incident:
        """同一指纹有多个未关闭的事件（人工拆分过）：成员跟着自己走——归入它最近一条告警
        所在的事件；新成员，或它所在的事件已关闭，归最早的那个（原事件）。"""
        incident_id = self._alerts.member_incident(stored.alert.source, stored.alert.label_hash)
        return next((c for c in match.candidates if c.id == incident_id), match.incident)

    # ---------- 二级关联（根目录第 4 条） ----------

    def _link_cascade(self, incident: m.Incident, now: datetime) -> m.Incident:
        """新开的事件按依赖图挂到上游的组下；没有可挂的父，就看它是不是已有组的疑似根因。

        候选父事件：在它直接或间接依赖的服务上、未关闭、在 link_window 内开出的事件。
        - 有候选：取最上游的（它依赖的服务里没有别的候选），同一层取最早开的；
          候选本身是子事件时挂到它的父上——父子只有一层，parent_id 一律指向组的根。
        - 没有候选：它自己是组的根。依赖它的服务上已有未关闭、在窗口内开出的组（根事件）时，
          不收编它们（不做 re-root），只在两边时间线记"疑似更上游根因，待确认"。
        """
        graph = self._rulebooks["dependencies"].graph
        since = now - graph.link_window
        candidates = self._incidents.unresolved_for_services(graph.upstream_of(incident.service), since)
        if candidates:
            services = {c.service for c in candidates}
            # 已按开出先后排序，所以第一个满足"最上游"的就是同一层里最早开的
            top = next(c for c in candidates if not graph.upstream_of(c.service) & services)
            parent = self._incidents.get(top.parent_id) if top.parent_id else top
            return self._incidents.link_parent(incident, parent, graph_version=graph.version, now=now)

        groups = [
            g for g in self._incidents.unresolved_for_services(graph.downstream_of(incident.service), since)
            if g.parent_id is None
        ]
        if groups:
            self._incidents.note_suspected_root(incident, groups, now=now)
        return incident

    def _resolved(self, stored: StoredAlert, settings: CorrelateSettings) -> object:
        """resolved 跟着它对应的 firing 走：归入那条 firing 所在的事件（即使事件已关闭）。

        找不到：聚合中的指纹留在聚合里待定（它的 firing 可能也在待定），由 _aggregate 决定；
        否则抑制。
        """
        incident_id = self._alerts.incident_of_occurrence(stored)
        if incident_id is not None:
            self._alerts.attach(stored.id, incident_id)
            return incident_id
        if settings.aggregation:
            return HELD
        self._alerts.suppress(stored.id, RESOLVED_WITHOUT_INCIDENT)
        return None

