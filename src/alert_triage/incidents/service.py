"""事件状态机：对事件的每一种操作。

只负责"怎么改"和"能不能改"，不决定"什么时候改"——那是 correlate 的事。
每个操作都会写一条时间线；"现在"由调用方传入（来自 Clock）。

自动操作（actor = system）和人工操作分开成不同的方法：
- 自动操作遇到 manual_lock 抛 IncidentLocked，不改状态（根目录第 14 条）；
- 人工 ack / 重开会设 manual_lock。
追加告警、升级严重度、恢复标记、flapping 标记不改变状态和归属，被锁的事件也照常执行。
"""

from dataclasses import replace
from datetime import datetime

from alert_triage.incidents import model as m
from alert_triage.incidents.model import Incident, TimelineEntry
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
    ) -> Incident:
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
        if recurrence_of:
            detail["recurrence_of"] = recurrence_of
        return self._repo.create(incident, TimelineEntry(at=now, kind=m.OPENED, detail=detail))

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

    def set_flapping(self, incident: Incident, flapping: bool, *, now: datetime) -> Incident:
        if incident.flapping == flapping:
            return incident
        updated = replace(incident, flapping=flapping)
        kind = m.FLAPPING_MARKED if flapping else m.FLAPPING_CLEARED
        self._repo.update(updated, TimelineEntry(at=now, kind=kind))
        return updated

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

    def ack(self, incident: Incident, *, actor: str, now: datetime) -> Incident:
        updated = replace(_transition(incident, "ack"), acked_at=now, manual_lock=True)
        self._repo.update(updated, TimelineEntry(at=now, kind=m.ACKED, actor=actor))
        return updated

    def resolve(self, incident: Incident, *, actor: str, now: datetime) -> Incident:
        updated = replace(_transition(incident, "resolved"), resolved_at=now)
        self._repo.update(updated, TimelineEntry(at=now, kind=m.RESOLVED, actor=actor))
        return updated

    def manual_reopen(self, incident: Incident, *, actor: str, now: datetime) -> Incident:
        updated = replace(
            _transition(incident, "open"), resolved_at=None, recovered_at=None, manual_lock=True
        )
        self._repo.update(updated, TimelineEntry(at=now, kind=m.MANUAL_REOPEN, actor=actor))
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
