"""事件状态机：对事件的每一种操作。

只负责"怎么改"和"能不能改"，不决定"什么时候改"——那是 correlate 的事。
每个操作都会写一条时间线；"现在"由调用方传入（来自 Clock）。

自动操作（actor = system）和人工操作分开成不同的方法：
- 自动操作遇到 manual_lock 抛 IncidentLocked，不改状态（根目录第 14 条）；
- 人工 ack / 重开会设 manual_lock。
追加告警、升级严重度、恢复标记、flapping 标记不改变状态和归属，被锁的事件也照常执行。
"""

from dataclasses import replace
from datetime import datetime, timedelta

from alert_triage.incidents import model as m
from alert_triage.incidents.model import Incident, TimelineEntry
from alert_triage.storage.alerts import AlertRepository
from alert_triage.storage.incidents import IncidentRepository


class IncidentService:
    def __init__(self, repo: IncidentRepository) -> None:
        self._repo = repo

    # ---------- 开事件与追加 ----------

    def open(
        self,
        *,
        fingerprint: str,
        service: str,
        alertname: str,
        severity: str,
        fingerprint_rule: tuple[str, int],
        now: datetime,
        correlate_rule: tuple[str, int] | None = None,
        recurrence_of: int | None = None,
        raw_severity: str | None = None,
        aggregation: dict | None = None,
    ) -> Incident:
        """开事件。raw_severity：告警的 severity 标签无法识别时传入原值，记进时间线。

        aggregation：8b 聚合开的事件传入开事件的原因（threshold / hold）和成员数，记进时间线；
        hold 开的事件之后由 notify 只发工单、不 page。
        """
        _check_severity(severity)
        incident = Incident(
            fingerprint=fingerprint,
            service=service,
            alertname=alertname,
            status="open",
            severity=severity,
            opened_at=now,
            fingerprint_rule_id=fingerprint_rule[0],
            fingerprint_rule_version=fingerprint_rule[1],
            correlate_rule_id=correlate_rule[0] if correlate_rule else None,
            correlate_rule_version=correlate_rule[1] if correlate_rule else None,
            recurrence_of=recurrence_of,
        )
        detail = {"severity": severity, "fingerprint_rule": list(fingerprint_rule)}
        if correlate_rule:
            detail["correlate_rule"] = list(correlate_rule)
        if raw_severity is not None:
            detail["raw_severity"] = raw_severity
        if aggregation is not None:
            detail["aggregation"] = aggregation
        original_entry = None
        if recurrence_of:
            # 复发：新事件注明"复发自"，原事件同时追加"复发为"（同一事务）
            detail["recurrence_of"] = recurrence_of
            original_entry = TimelineEntry(at=now, kind=m.RECURRED_AS)
        return self._repo.create(
            incident, TimelineEntry(at=now, kind=m.OPENED, detail=detail), original_entry
        )

    def get(self, incident_id: int) -> Incident | None:
        return self._repo.get(incident_id)

    def recovered_unresolved(self) -> list[Incident]:
        """告警已全部恢复、还没关闭的事件（8c 静默计时中）。"""
        return self._repo.recovered_unresolved()

    def match_fingerprint(
        self, fingerprint: str, *, now: datetime, reopen_window: timedelta = m.DEFAULT_REOPEN_WINDOW
    ) -> m.FingerprintMatch:
        """新告警到来时，告诉 correlate 这个指纹该归入、重开、关联复发，还是新建。

        重开窗口包含边界：resolved 后恰好 reopen_window 时仍算复发。
        """
        unresolved = self._repo.unresolved_for_fingerprint(fingerprint)
        if unresolved:
            # 拆分后会有多个：默认归最早的（原事件），candidates 交给 correlate 按成员选
            return m.FingerprintMatch(m.ACTIVE, unresolved[0], tuple(unresolved) if len(unresolved) > 1 else ())
        incident = self._repo.latest_for_fingerprint(fingerprint)
        if incident is None:
            return m.FingerprintMatch(m.NEW)
        if now - incident.resolved_at > reopen_window:
            return m.FingerprintMatch(m.NEW)
        # 人已确认关闭（可能写了 RCA）的事件不自动重开，复发是新的事件
        kind = m.RECURRENCE if incident.manual_lock else m.REOPEN
        return m.FingerprintMatch(kind, incident)

    def attach_alerts(self, incident: Incident, *, count: int, members: int, now: datetime) -> None:
        """记录一批告警归入事件。批量归入只记一条（背压，根目录第 9 条）。"""
        self._repo.append(
            incident.id,
            TimelineEntry(at=now, kind=m.ALERTS_ATTACHED, detail={"count": count, "members": members}),
        )

    def escalate(self, incident: Incident, severity: str, *, reason: str, now: datetime) -> Incident:
        """只升不降：不高于当前严重度时什么都不做，也不记时间线。"""
        _check_severity(severity)
        if _rank(severity) <= _rank(incident.severity):
            return incident
        updated = replace(incident, severity=severity)
        self._repo.update(
            updated,
            TimelineEntry(
                at=now, kind=m.ESCALATED,
                detail={"from": incident.severity, "to": severity, "reason": reason},
            ),
        )
        return updated

    # ---------- 恢复与 flapping 标记（不改状态） ----------

    def mark_recovered(self, incident: Incident, *, now: datetime) -> Incident:
        """事件的所有告警都已恢复，开始 8c 的静默计时。"""
        if incident.recovered_at is not None:
            return incident
        updated = replace(incident, recovered_at=now)
        self._repo.update(updated, TimelineEntry(at=now, kind=m.RECOVERED))
        return updated

    def clear_recovered(self, incident: Incident, *, now: datetime) -> Incident:
        """静默期内又有告警 firing：取消恢复计时（时间线记一次 flap）。"""
        if incident.recovered_at is None:
            return incident
        updated = replace(incident, recovered_at=None)
        self._repo.update(updated, TimelineEntry(at=now, kind=m.RECOVERY_CLEARED))
        return updated

    def await_manual_resolve(self, incident: Incident, *, now: datetime) -> bool:
        """被锁的事件告警已全部恢复：提醒人工确认关闭，不改状态。

        每次恢复只提醒一次：本次恢复（recovered_at）之后已经提醒过就什么都不做。
        恢复后又 firing、再次恢复，recovered_at 会更新，所以会再提醒一次。
        返回是否新写了提醒，notify 据此决定要不要发通知。
        """
        if not incident.manual_lock or incident.status == "resolved" or incident.recovered_at is None:
            raise ValueError(
                f"{incident.display_id}: only a locked, unresolved, recovered incident awaits manual resolve"
            )
        already = any(
            e.kind == m.AWAITING_MANUAL_RESOLVE and e.at >= incident.recovered_at
            for e in self._repo.timeline(incident.id)
        )
        if already:
            return False
        self._repo.append(incident.id, TimelineEntry(at=now, kind=m.AWAITING_MANUAL_RESOLVE))
        return True

    def set_flapping(
        self, incident: Incident, flapping: bool, *, now: datetime, detail: dict | None = None
    ) -> Incident:
        """标记或取消 flapping（8d）。已经是这个状态就什么都不做，也不记时间线。"""
        if incident.flapping == flapping:
            return incident
        updated = replace(incident, flapping=flapping)
        kind = m.FLAPPING_MARKED if flapping else m.FLAPPING_CLEARED
        self._repo.update(updated, TimelineEntry(at=now, kind=kind, detail=detail or {}))
        return updated

    # ---------- 二级关联（不改状态） ----------

    def link_parent(self, child: Incident, parent: Incident, *, graph_version: int, now: datetime) -> Incident:
        """把子事件挂到父事件下（根目录第 4 条），两边的时间线都记一条，同一事务。

        父事件可以是被锁的：挂入子事件不改变父事件的归属和状态（第 14 条）。
        """
        updated = replace(child, parent_id=parent.id)
        self._repo.update(
            updated,
            TimelineEntry(
                at=now, kind=m.LINKED_TO_PARENT,
                detail={"parent": parent.id, "root_service": parent.service, "graph_version": graph_version},
            ),
            others=((parent.id, TimelineEntry(
                at=now, kind=m.CHILD_LINKED, detail={"child": child.id, "service": child.service},
            )),),
        )
        return updated

    def manual_link(
        self, child: Incident, parent: Incident, *, in_graph: bool, graph_version: int, actor: str, now: datetime,
        comment: str | None = None,
    ) -> Incident:
        """人工挂接：把一个组的根（child）挂到 parent 下，它的子事件一起移过去。
        用来确认"疑似更上游根因"——不做 re-root（根目录第 4 条）留下的那一步由人来做。

        - 父子仍然只有一层：child 的子事件直接挂到 parent 下（parent_id 一律指向组的根）。
        - 被移动的事件都加 manual_lock（归属是人定的，第 14 条）；parent 的归属和状态不变，不加锁。
        - parent 不在 child 的依赖图上游也允许（人比依赖图知道得多），时间线注明 in_dependency_graph。
        - 拒绝：挂到自己下面（ValueError）；child 或 parent 已关闭、child 不是组的根（已经挂在别处）、
          parent 本身是子事件（会变成两层）（InvalidTransition）。
        全部在一个事务里，两边时间线都记操作人。
        """
        if child.id == parent.id:
            raise ValueError(f"{child.display_id} cannot be linked under itself")
        for incident in (child, parent):
            if incident.status == "resolved":
                raise m.InvalidTransition(f"{incident.display_id} is resolved; only open incidents can be linked")
        if child.parent_id is not None:
            raise m.InvalidTransition(
                f"{child.display_id} is already a child of INC-{child.parent_id}; only a group root can be linked")
        if parent.parent_id is not None:
            raise m.InvalidTransition(
                f"{parent.display_id} is a child of INC-{parent.parent_id}; link under the group root instead")

        grandchildren = self._repo.children(child.id)
        with self._repo.atomic():
            for g in grandchildren:
                self._repo.update(replace(g, parent_id=parent.id, manual_lock=True), TimelineEntry(
                    at=now, kind=m.LINKED_TO_PARENT, actor=actor,
                    detail={"parent": parent.id, "root_service": parent.service, "manual": True, "via": child.id}))
            linked = replace(child, parent_id=parent.id, manual_lock=True)
            self._repo.update(
                linked,
                TimelineEntry(at=now, kind=m.LINKED_TO_PARENT, actor=actor, detail=_noted({
                    "parent": parent.id, "root_service": parent.service, "manual": True,
                    "in_dependency_graph": in_graph, "graph_version": graph_version}, comment)),
                others=((parent.id, TimelineEntry(at=now, kind=m.CHILD_LINKED, actor=actor, detail=_noted({
                    "child": child.id, "service": child.service, "manual": True,
                    "moved_children": [g.id for g in grandchildren]}, comment))),),
            )
        return linked

    def unlink(self, child: Incident, *, actor: str, now: datetime, comment: str | None = None) -> Incident:
        """人工解除挂接：把一个子事件从它的父事件下移出，重新成为独立的根。

        - 引擎按依赖图挂的和人工挂的都能解除（人工操作优先，根目录第 14 条）。
        - 只移出这一个事件；它当初挂接时一起带过来的事件不跟着动（父子只有一层，各自独立）。
        - 保持 / 加上 manual_lock：归属仍然是人定的，自动逻辑不能再改（引擎也只在新开事件时挂接）。
        - 父事件的状态不变；它在等子事件关闭的话，少了这一个，之后由 tick 照常判断。
        - 拒绝（InvalidTransition）：已关闭的事件；本来就不是子事件。
        子事件记 unlinked_from（notify 据此给它自己的团队发 ticket：现在归你们负责），
        父事件记 child_unlinked；同一事务，两边都记操作人和 comment。
        """
        if child.status == "resolved":
            raise m.InvalidTransition(f"{child.display_id} is resolved; only open incidents can be unlinked")
        if child.parent_id is None:
            raise m.InvalidTransition(f"{child.display_id} is not linked under another incident")
        parent_id = child.parent_id
        unlinked = replace(child, parent_id=None, manual_lock=True)
        self._repo.update(
            unlinked,
            TimelineEntry(at=now, kind=m.UNLINKED_FROM, actor=actor, detail=_noted({"parent": parent_id}, comment)),
            others=((parent_id, TimelineEntry(at=now, kind=m.CHILD_UNLINKED, actor=actor,
                                              detail=_noted({"child": child.id, "service": child.service},
                                                            comment))),),
        )
        return unlinked

    def note_suspected_root(self, upstream: Incident, roots: list[Incident], *, now: datetime) -> None:
        """不做 re-root：更上游的事件后开出时，只在已有组的根上记"疑似更上游根因，待确认"，
        新事件上记它可能是哪些组的根因。不改任何事件的父子关系。"""
        self._repo.append_many((
            *((root.id, TimelineEntry(
                at=now, kind=m.SUSPECTED_UPSTREAM_ROOT,
                detail={"incident": upstream.id, "service": upstream.service},
            )) for root in roots),
            (upstream.id, TimelineEntry(
                at=now, kind=m.POSSIBLE_ROOT_OF, detail={"incidents": [r.id for r in roots]},
            )),
        ))

    def unresolved_for_services(self, services: frozenset[str], opened_since: datetime) -> list[Incident]:
        return self._repo.unresolved_for_services(services, opened_since)

    def unresolved_children(self, incident: Incident) -> int:
        return self._repo.unresolved_children(incident.id)

    def flapping_incidents(self) -> list[Incident]:
        """已标记 flapping 的事件（含已关闭的）。"""
        return self._repo.flapping()

    def flapping_marked_at(self, incident: Incident) -> datetime | None:
        """这一次被标记 flapping 的时间（时间线里最后一条"标记"）；没被标记返回 None。"""
        if not incident.flapping:
            return None
        marks = [e.at for e in self._repo.timeline(incident.id) if e.kind == m.FLAPPING_MARKED]
        return marks[-1] if marks else None

    def remind_flapping(self, incident: Incident, *, firings: int, now: datetime) -> bool:
        """标记满过期时间仍在抖动：时间线记一次提醒，交给 notify（根目录第 5 条）。

        每次标记只提醒一次：这一次标记之后已经提醒过就什么都不做；取消后再次标记会再提醒。
        firings 是标记以来抖动最多的成员 firing 的次数，被抑制的通知数因此可见。
        返回是否新写了提醒。
        """
        marked_at = self.flapping_marked_at(incident)
        if marked_at is None:
            raise ValueError(f"{incident.display_id}: only a flapping incident can be reminded")
        already = any(
            e.kind == m.FLAPPING_PERSISTING and e.at >= marked_at for e in self._repo.timeline(incident.id)
        )
        if already:
            return False
        self._repo.append(
            incident.id, TimelineEntry(at=now, kind=m.FLAPPING_PERSISTING, detail={"firings": firings})
        )
        return True

    # ---------- 自动改状态（受 manual_lock 约束） ----------

    def auto_resolve(self, incident: Incident, *, now: datetime) -> Incident:
        _check_unlocked(incident, "resolve")
        updated = replace(_transition(incident, "resolved"), resolved_at=now)
        self._repo.update(updated, TimelineEntry(at=now, kind=m.RESOLVED))
        return updated

    def reopen(self, incident: Incident, *, now: datetime) -> Incident:
        """重开窗口内同一指纹再次触发：回到 open（根目录第 7 条）。"""
        _check_unlocked(incident, "reopen")
        updated = replace(_transition(incident, "open"), resolved_at=None, recovered_at=None)
        self._repo.update(updated, TimelineEntry(at=now, kind=m.REOPENED))
        return updated

    # ---------- 人工操作 ----------
    # 每个人工操作都可以带一条操作人写的 comment，记在这次操作的时间线条目里（detail.comment）。
    # 规范化（去空白、空的当没写、长度上限）在接入边界（api）做，这里收到的要么是 None，要么是有内容的文本。

    def comment(self, incident: Incident, *, actor: str, now: datetime, comment: str) -> TimelineEntry:
        """单独的一条评论：只追加时间线，不改事件。

        任何状态都可以评论（关闭后补复盘记录也常见）。不加 manual_lock：锁表达"归属和状态是人定的"
        （根目录第 14 条），评论两样都没改。不通知（路由表）。
        """
        entry = TimelineEntry(at=now, kind=m.COMMENTED, actor=actor, detail={"comment": comment})
        self._repo.append(incident.id, entry)
        return entry

    def ack(self, incident: Incident, *, actor: str, now: datetime, comment: str | None = None) -> Incident:
        updated = replace(_transition(incident, "ack"), acked_at=now, manual_lock=True)
        self._repo.update(updated, TimelineEntry(at=now, kind=m.ACKED, actor=actor, detail=_noted({}, comment)))
        return updated

    def resolve(self, incident: Incident, *, actor: str, now: datetime, comment: str | None = None) -> Incident:
        updated = replace(_transition(incident, "resolved"), resolved_at=now)
        self._repo.update(updated, TimelineEntry(at=now, kind=m.RESOLVED, actor=actor, detail=_noted({}, comment)))
        return updated

    def split(
        self, incident: Incident, members: set[tuple[str, str]], alerts: AlertRepository, *,
        actor: str, now: datetime, comment: str | None = None,
    ) -> Incident:
        """把一部分成员（来源 + label_hash）连同它们的告警移到一个新事件，返回新事件。

        - 新事件：同一指纹、同一父事件，`open`，按移走成员最近一条告警的 severity 重算级别；
          第一条时间线是 split_from（不是 opened：人工操作不通知）。
        - 两个事件都加 manual_lock（人工决定了归属，自动逻辑不能再改）。
        - 移走后哪边已经没有 firing 的成员，就标记恢复（8c），之后由 tick 照常处理
          （被锁的事件不会自动关闭，只提醒人工确认）。
        - 之后的告警怎么分：成员跟着自己走，新成员归原事件（correlate 实现）。
        全部在一个事务里。已关闭的事件不能拆（InvalidTransition）；没选成员、选了不属于
        这个事件的成员、选了全部成员 -> ValueError。
        """
        if incident.status == "resolved":
            raise m.InvalidTransition(f"{incident.display_id}: a resolved incident cannot be split")
        current = {(x["source"], x["label_hash"]): x for x in alerts.members(incident.id)}
        if not members:
            raise ValueError("choose at least one member to move")
        unknown = members - current.keys()
        if unknown:
            raise ValueError(f"not members of {incident.display_id}: {sorted(unknown)}")
        if members == current.keys():
            raise ValueError("cannot move every member; at least one must stay")

        severity = max(
            (m.normalize_severity(current[key]["labels"].get("severity"))[0] for key in members), key=_rank
        )
        with self._repo.atomic():
            new = self._repo.create(
                replace(incident, id=None, status="open", severity=severity, opened_at=now, manual_lock=True,
                        flapping=False, acked_at=None, resolved_at=None, recovered_at=None, recurrence_of=None),
                TimelineEntry(at=now, kind=m.SPLIT_FROM, actor=actor,
                              detail=_noted({"incident": incident.id, "members": len(members), "severity": severity},
                                            comment)),
            )
            moved = alerts.move_members(incident.id, new.id, members)
            original = replace(incident, manual_lock=True)
            self._repo.update(original, TimelineEntry(
                at=now, kind=m.SPLIT, actor=actor,
                detail=_noted({"incident": new.id, "members": len(members), "alerts": moved}, comment)))
            if alerts.active_members(new.id) == 0:
                new = self.mark_recovered(new, now=now)
            if alerts.active_members(incident.id) == 0:
                self.mark_recovered(original, now=now)
        return new

    def manual_reopen(self, incident: Incident, *, actor: str, now: datetime, comment: str | None = None) -> Incident:
        updated = replace(
            _transition(incident, "open"), resolved_at=None, recovered_at=None, manual_lock=True
        )
        self._repo.update(updated, TimelineEntry(at=now, kind=m.MANUAL_REOPEN, actor=actor,
                                                 detail=_noted({}, comment)))
        return updated


def _transition(incident: Incident, to: str) -> Incident:
    if (incident.status, to) not in m.ALLOWED_TRANSITIONS:
        raise m.InvalidTransition(f"{incident.display_id}: {incident.status} -> {to} is not allowed")
    return replace(incident, status=to)


def _check_unlocked(incident: Incident, action: str) -> None:
    if incident.manual_lock:
        raise m.IncidentLocked(f"{incident.display_id} is manually locked; cannot auto-{action}")


def _check_severity(severity: str) -> None:
    if severity not in m.SEVERITY_ORDER:
        raise ValueError(f"unknown severity {severity!r}; expected one of {m.SEVERITY_ORDER}")


def _rank(severity: str) -> int:
    return m.SEVERITY_ORDER.index(severity)


def _noted(detail: dict, comment: str | None) -> dict:
    """人工操作的时间线细节：有 comment 就加上，没有就不加这个键（不写 "comment": null）。"""
    return {**detail, "comment": comment} if comment else detail
