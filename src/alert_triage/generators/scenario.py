"""场景的数据结构，以及把它渲染成两种接入格式的请求体。

场景里的时间都是**相对场景开始的偏移量**：同一个场景可以从任意时刻回放，
导出成文件后也不带具体日期。回放时才用 render_body(step, start) 填入真实时间。
所有内容都是合成的：服务名、pod 名都是编出来的，不含真实 IP。
"""

from dataclasses import dataclass
from datetime import datetime, timedelta

from alert_triage.ingest.generic import PRIORITY_TO_SEVERITY

FORMATS = ("alertmanager", "generic")
SEVERITY_TO_PRIORITY = {severity: priority for priority, severity in PRIORITY_TO_SEVERITY.items()}
_NOT_ENDED = "0001-01-01T00:00:00Z"  # Alertmanager 表示"还没结束"的写法


@dataclass(frozen=True)
class SyntheticAlert:
    """一条合成告警，按 Prometheus 的结构描述（labels 里必须有 service、alertname、severity）。"""

    status: str                  # firing / resolved
    labels: dict[str, str]
    starts: timedelta            # 故障开始，相对场景开始
    ends: timedelta | None = None  # 只有 resolved 才有
    summary: str = ""


@dataclass(frozen=True)
class Step:
    """场景的一步：在 at 这一刻，某个来源用某种格式发出一个请求。"""

    at: timedelta
    format: str
    source: str
    alerts: tuple[SyntheticAlert, ...]


@dataclass(frozen=True)
class Scenario:
    name: str
    description: str
    steps: tuple[Step, ...]  # 按 at 排好序
    until: timedelta         # 回放要把时钟推进到这里：所有静默期、窗口都已走完


def render_body(step: Step, start: datetime) -> tuple[str, object]:
    """把一步渲染成 (接入路径, 请求体)，时间 = start + 偏移量。"""
    path = f"/alerts/{step.format}?source={step.source}"
    if step.format == "alertmanager":
        return path, _alertmanager(step, start)
    return path, _generic(step, start)


def _iso(start: datetime, offset: timedelta) -> str:
    return (start + offset).strftime("%Y-%m-%dT%H:%M:%SZ")


def _alertmanager(step: Step, start: datetime) -> dict:
    """一个 Alertmanager webhook：同一组告警一起发，status 取组内是否还有 firing。"""
    first = step.alerts[0].labels
    return {
        "version": "4",
        "groupKey": f'{{}}:{{alertname="{first["alertname"]}"}}',
        "status": "firing" if any(a.status == "firing" for a in step.alerts) else "resolved",
        "receiver": "alert-triage",
        "groupLabels": {"alertname": first["alertname"]},
        "alerts": [
            {
                "status": alert.status,
                "labels": alert.labels,
                "annotations": {"summary": alert.summary} if alert.summary else {},
                "startsAt": _iso(start, alert.starts),
                "endsAt": _NOT_ENDED if alert.ends is None else _iso(start, alert.ends),
            }
            for alert in step.alerts
        ],
    }


def _generic(step: Step, start: datetime) -> list[dict]:
    """generic 格式（自研监控）：只有一个时间，firing 填开始、resolved 填结束。"""
    items = []
    for index, alert in enumerate(step.alerts):
        labels = dict(alert.labels)
        service, metric = labels.pop("service"), labels.pop("alertname")
        priority = SEVERITY_TO_PRIORITY[labels.pop("severity")]
        when = alert.starts if alert.status == "firing" else alert.ends
        items.append({
            "event_id": f"evt-{step.source}-{int(step.at.total_seconds())}-{index}",
            "service": service,
            "metric": metric,
            "priority": priority,
            "state": "triggered" if alert.status == "firing" else "resolved",
            "occurred_at": int((start + when).timestamp()),
            "message": alert.summary,
            "tags": labels,
        })
    return items
