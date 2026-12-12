"""场景报告：在进程内回放一个场景（临时库、假时钟），把结果整理成一段可读的文字。

用于展示跑不了实时的场景（flapping 要 90 分钟），也方便复现：同一个场景每次报告都一样。
需要开发依赖里的 httpx（FastAPI 的 TestClient 依赖它）：pip install -c constraints.txt -e ".[dev]"。
"""

import tempfile
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from alert_triage.app import create_app
from alert_triage.clock import FakeClock
from alert_triage.generators.replay import Replayer
from alert_triage.generators.scenario import Scenario
from alert_triage.incidents.model import Incident, TimelineEntry
from alert_triage.storage.alerts import CONSERVATION_PARTS, AlertRepository
from alert_triage.storage.incidents import IncidentRepository
from alert_triage.storage.notifications import NotificationRecord, NotificationRepository
from alert_triage.storage.sqlite import connect

START = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)  # 报告只显示相对时间，起点取多少都一样
# 默认省略的时间线条目：数量多、信息少，--full 才显示
NOISY = frozenset({"alerts_attached", "recovered", "recovery_cleared"})


class MissingDevDependency(RuntimeError):
    pass


def replay(scenario: Scenario, db_path: str) -> None:
    """用交付的规则文件起一个应用，把场景回放到 scenario.until。"""
    try:
        from fastapi.testclient import TestClient
    except RuntimeError as error:  # starlette 在没装 httpx 时抛 RuntimeError
        raise MissingDevDependency(
            'report needs the dev dependencies: pip install -c constraints.txt -e ".[dev]"') from error
    clock = FakeClock(START)
    with TestClient(create_app(db_path=db_path, clock=clock, correlate_interval=None)) as client:
        Replayer(
            post=lambda path, body: client.post(path, json=body).status_code,
            correlate=lambda: client.portal.call(client.app.state.runner.step),
            clock=clock,
            start=START,
        ).play(scenario)


def report(scenario: Scenario, full: bool = False) -> str:
    with tempfile.TemporaryDirectory() as tmp:
        db_path = str(Path(tmp) / "report.db")
        replay(scenario, db_path)
        with closing(connect(db_path)) as conn:
            incidents, notifications = IncidentRepository(conn), NotificationRepository(conn)
            lines = [f"scenario {scenario.name}: {scenario.description}",
                     f"{len(scenario.steps)} requests, replayed to +{scenario.until}", ""]
            for incident in incidents.all():
                lines += _incident(incident, incidents.timeline(incident.id),
                                   notifications.for_incident(incident.id), full)
            lines.append(_notifications(notifications))
            lines.append(_conservation(AlertRepository(conn).conservation()))
    return "\n".join(lines)


def _incident(incident: Incident, timeline: list[TimelineEntry], sent: list[NotificationRecord],
              full: bool) -> list[str]:
    head = f"{incident.display_id} {incident.service} {incident.alertname} {incident.severity} {incident.status}"
    if incident.parent_id is not None:
        head += f" (child of INC-{incident.parent_id})"
    if incident.flapping:
        head += " [flapping]"
    lines = [head]
    lines += [f"  {_offset(entry.at - START)} {entry.kind}" for entry in timeline
              if full or entry.kind not in NOISY]
    lines += [f"  {_offset(n.at - START)} >> {n.level} to {', '.join(n.teams)}: {n.message}"
              for n in sent if n.outcome == "sent"]
    return lines + [""]


def _notifications(notifications: NotificationRepository) -> str:
    sent = ", ".join(f"{level} {n}" for level, n in notifications.sent_by_level().items()) or "none"
    suppressed = ", ".join(f"{reason} {n}" for reason, n in notifications.suppressed_by_reason().items()) or "none"
    return f"notifications sent: {sent}; suppressed: {suppressed}"


def _offset(delta: timedelta) -> str:
    seconds = int(delta.total_seconds())
    return f"+{seconds // 3600}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


def _conservation(c: dict[str, int]) -> str:
    balanced = c["received"] == sum(c[p] for p in CONSERVATION_PARTS)
    return (f"conservation: received {c['received']} = "
            + " + ".join(f"{p} {c[p]}" for p in CONSERVATION_PARTS)
            + ("  (balanced)" if balanced else "  (NOT BALANCED)"))
