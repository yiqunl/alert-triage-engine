"""RCA 草稿：按模板把一个事件已有的数据整理成 Markdown，不调大模型。

每一句都来自已有数据（事件、时间线、成员、子事件、通知记录），不推测原因；
"根本原因"和"改进项"留给人填。纯函数：数据由调用方（api）从 repository 取好传进来。
草稿是对外的输出，用英文（和日志、API 字段一样）。
"""

import json
from dataclasses import dataclass
from datetime import datetime, timedelta

from alert_triage.incidents import model as m
from alert_triage.incidents.model import Incident, TimelineEntry
from alert_triage.storage.notifications import NotificationRecord

# 时间线里数量多、信息少的条目：只给条数，不逐条列出（和 report 命令的默认一致）
NOISY = frozenset({m.ALERTS_ATTACHED, m.RECOVERED, m.RECOVERY_CLEARED})
MAX_MEMBERS = 10  # 成员很多（风暴）时只列告警条数最多的几个


@dataclass(frozen=True)
class RcaInput:
    incident: Incident
    timeline: list[TimelineEntry]
    summary: dict           # AlertRepository.incident_summary()
    members: list[dict]     # AlertRepository.members()
    children: list[Incident]
    notifications: list[NotificationRecord]
    now: datetime


def draft(data: RcaInput) -> str:
    sections = [_header(data), _impact(data), _timeline(data), _clues(data), _noise(data),
                _notified(data), _rules(data), _to_fill()]
    return "\n\n".join("\n".join(lines) for lines in sections) + "\n"


def _header(d: RcaInput) -> list[str]:
    i = d.incident
    end = i.resolved_at or d.now
    lines = [f"# RCA draft: {i.display_id} {i.service} {i.alertname}", "",
             "_Generated from recorded data only. Sections marked TODO are for a person to fill in._", "",
             "## Summary", "",
             f"- Service: {i.service}",
             f"- Alert: {i.alertname}",
             f"- Severity: {i.severity}",
             f"- Status: {i.status}" + (" (manual lock)" if i.manual_lock else ""),
             f"- Opened: {_t(i.opened_at)}"]
    first = d.summary["first_starts_at"]
    # 故障比开事件早（startsAt 很久以前、8b 聚合等了一阵）才写；同一秒内的差别是处理耗时，不写
    if first is not None and i.opened_at - first >= timedelta(seconds=1):
        lines.append(f"- Earliest alert startsAt: {_t(first)}")
    if i.acked_at is not None:
        lines.append(f"- Acknowledged: {_t(i.acked_at)} ({_duration(i.acked_at - i.opened_at)} after opening)")
    if i.resolved_at is not None:
        lines.append(f"- Resolved: {_t(i.resolved_at)}")
    lines.append(f"- Duration: {_duration(end - i.opened_at)}" + ("" if i.resolved_at else " so far (not resolved)"))
    return lines


def _impact(d: RcaInput) -> list[str]:
    s = d.summary
    lines = ["## Impact", "",
             f"- {s['members']} member(s) (source + label set) from {len(s['sources'])} source(s): "
             + (", ".join(s["sources"]) or "none")]
    if d.children:
        lines.append(f"- {len(d.children)} downstream incident(s) linked under this one:")
        lines += [f"  - {c.display_id} {c.service} {c.alertname} {c.severity} {c.status}" for c in d.children]
    if d.members:
        top = sorted(d.members, key=lambda x: (-x["alerts"], x["source"], x["label_hash"]))[:MAX_MEMBERS]
        lines += ["", "| source | labels | latest status | alerts |", "|---|---|---|---|"]
        lines += [f"| {x['source']} | {_labels(x['labels'])} | {x['status']} | {x['alerts']} |" for x in top]
        if len(d.members) > len(top):
            lines.append(f"\n{len(d.members) - len(top)} more member(s) not listed.")
    return lines


def _timeline(d: RcaInput) -> list[str]:
    lines = ["## Timeline (UTC)", "", "| time | event | by | detail |", "|---|---|---|---|"]
    omitted: dict[str, int] = {}
    for e in d.timeline:
        if e.kind in NOISY:
            omitted[e.kind] = omitted.get(e.kind, 0) + 1
            continue
        lines.append(f"| {_t(e.at)} | {e.kind} | {e.actor} | {_detail(e.detail)} |")
    if omitted:
        lines.append("\nNot listed: " + ", ".join(f"{n} {kind}" for kind, n in sorted(omitted.items())) + ".")
    return lines


def _clues(d: RcaInput) -> list[str]:
    """根因线索：只复述关联引擎和人记下的事实，不下结论。"""
    i = d.incident
    lines = ["## Root-cause clues", ""]
    for e in d.timeline:
        x = e.detail
        if e.kind == m.LINKED_TO_PARENT and "via" not in x:
            how = f"manually by {e.actor}" if x.get("manual") else "by the dependency graph"
            lines.append(f"- Linked under INC-{x['parent']} ({x['root_service']}) {how}: "
                         "this incident is treated as a downstream symptom.")
            if x.get("in_dependency_graph") is False:
                lines.append(f"  - {x['root_service']} is not upstream of {i.service} in the dependency graph.")
        elif e.kind == m.LINKED_TO_PARENT:
            lines.append(f"- Moved under INC-{x['parent']} ({x['root_service']}) by {e.actor}, "
                         f"together with INC-{x['via']}.")
        elif e.kind == m.UNLINKED_FROM:
            lines.append(f"- Unlinked from INC-{x['parent']} by {e.actor}: no longer treated as a downstream symptom.")
        elif e.kind == m.CHILD_UNLINKED:
            lines.append(f"- INC-{x['child']} ({x['service']}) was unlinked from this group by {e.actor}.")
        elif e.kind == m.SUSPECTED_UPSTREAM_ROOT:
            lines.append(f"- INC-{x['incident']} on {x['service']} opened later further upstream: "
                         "suspected root cause, not re-rooted automatically, needs confirmation.")
        elif e.kind == m.POSSIBLE_ROOT_OF:
            lines.append("- Opened after existing incidents downstream; may be the root cause of "
                         + ", ".join(f"INC-{n}" for n in x["incidents"]) + ".")
        elif e.kind == m.FLAPPING_MARKED:
            lines.append("- Marked flapping: the same alert fired repeatedly within a short window.")
        elif e.kind == m.SPLIT:
            lines.append(f"- {x['members']} member(s) were split out to INC-{x['incident']} by {e.actor}.")
        elif e.kind == m.SPLIT_FROM:
            lines.append(f"- Split out of INC-{x['incident']} by {e.actor}.")
        elif e.kind == m.RECURRED_AS:
            lines.append(f"- Recurred as INC-{x['incident']} after it was resolved.")
    if i.recurrence_of is not None:
        lines.append(f"- Recurrence of INC-{i.recurrence_of}, which a person had resolved.")
    if d.children:
        lines.append(f"- Root of a cascade group with {len(d.children)} downstream incident(s).")
    if len(lines) == 2:
        lines.append("- No correlation clues were recorded for this incident.")
    return lines


def _noise(d: RcaInput) -> list[str]:
    s = d.summary
    suppressed: dict[str, int] = {}
    for n in d.notifications:
        if n.outcome == "suppressed":
            suppressed[n.suppress_reason] = suppressed.get(n.suppress_reason, 0) + 1
    lines = ["## Noise reduction", "",
             f"- {s['deliveries']} deliveries -> {s['alerts']} alert(s) after de-duplication "
             f"-> {s['members']} member(s) -> 1 incident."]
    if suppressed:
        lines.append("- Notifications suppressed: "
                     + ", ".join(f"{reason} {n}" for reason, n in sorted(suppressed.items())) + ".")
    else:
        lines.append("- No notifications were suppressed.")
    return lines


def _notified(d: RcaInput) -> list[str]:
    sent = [n for n in d.notifications if n.outcome == "sent"]
    lines = ["## Notifications sent", ""]
    if not sent:
        return lines + ["- None."]
    lines += ["| time | level | teams | message |", "|---|---|---|---|"]
    lines += [f"| {_t(n.at)} | {n.level} | {', '.join(n.teams)} | {_cell(n.message or '')} |" for n in sent]
    return lines


def _rules(d: RcaInput) -> list[str]:
    """命中的规则 id + 版本（根目录第 13 条）：规则之后变了，草稿仍说明当时按哪一版处理。"""
    i = d.incident
    lines = ["## Rules applied", "",
             f"- Fingerprint rule: {i.fingerprint_rule_id} v{i.fingerprint_rule_version}"]
    if i.correlate_rule_id is not None:
        lines.append(f"- Correlation rule: {i.correlate_rule_id} v{i.correlate_rule_version}")
    graph = sorted({e.detail["graph_version"] for e in d.timeline if "graph_version" in e.detail})
    if graph:
        lines.append("- Dependency graph: " + ", ".join(f"v{v}" for v in graph))
    teams = sorted({n.teams_version for n in d.notifications})
    if teams:
        lines.append("- Team ownership: " + ", ".join(f"v{v}" for v in teams))
    return lines


def _to_fill() -> list[str]:
    return ["## Root cause", "", "TODO: what actually failed, and why.", "",
            "## Action items", "", "TODO: | action | owner | due |"]


def _t(at: datetime) -> str:
    return at.strftime("%Y-%m-%d %H:%M:%S")


def _duration(delta: timedelta) -> str:
    seconds = int(delta.total_seconds())
    hours, rest = divmod(seconds, 3600)
    return f"{hours}h {rest // 60:02d}m {rest % 60:02d}s" if hours else f"{rest // 60}m {rest % 60:02d}s"


def _labels(labels: dict) -> str:
    return _cell(", ".join(f"{k}={v}" for k, v in sorted(labels.items())))


def _detail(detail: dict) -> str:
    return _cell(", ".join(f"{k}={v if isinstance(v, str) else json.dumps(v)}" for k, v in detail.items()))


def _cell(text: str) -> str:
    """Markdown 表格单元格里的 | 和换行会破坏表格。"""
    return text.replace("|", "\\|").replace("\n", " ")
