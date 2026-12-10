"""把 Prometheus Alertmanager 的 webhook 转换成内部告警。

请求体就是 Alertmanager 原样发来的 JSON。只取 alerts[] 里的单条告警，
外层的 receiver / groupLabels / commonLabels 是"一次通知"的概念，不保留。
"""

from dataclasses import replace
from datetime import datetime, timezone
from typing import Any

from alert_triage.clock import Clock
from alert_triage.ingest.model import Alert, Rejection
from alert_triage.ingest.quality import label_hash, quality_flags

REQUIRED_LABELS = ("service", "alertname")
STATUSES = ("firing", "resolved")


class InvalidWebhook(ValueError):
    """整个请求体无法识别为 Alertmanager webhook（不是单条告警的问题）。"""


def parse_webhook(body: Any, source: str, clock: Clock) -> list[Alert | Rejection]:
    """逐条转换 webhook 里的告警，返回结果与输入一一对应。

    单条告警有问题只拒绝这一条，不影响其他条。
    """
    if not isinstance(body, dict) or not isinstance(body.get("alerts"), list):
        raise InvalidWebhook("body must be an object with an 'alerts' list")

    now = clock.now()
    results: list[Alert | Rejection] = []
    for index, raw in enumerate(body["alerts"]):
        try:
            results.append(_parse_alert(raw, source, now))
        except _Reject as reject:
            results.append(Rejection(index=index, reason=str(reject)))
    return results


class _Reject(Exception):
    pass


def _parse_alert(raw: Any, source: str, now: datetime) -> Alert:
    if not isinstance(raw, dict):
        raise _Reject("alert must be an object")

    labels = raw.get("labels")
    if not isinstance(labels, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in labels.items()
    ):
        raise _Reject("labels must be an object of string values")
    for name in REQUIRED_LABELS:
        if not labels.get(name):
            raise _Reject(f"missing required label: {name}")

    status = raw.get("status")
    if status not in STATUSES:
        raise _Reject(f"status must be one of {STATUSES}, got {status!r}")

    annotations = raw.get("annotations") or {}
    if not isinstance(annotations, dict):
        raise _Reject("annotations must be an object")

    starts_at = _parse_time(raw.get("startsAt"), "startsAt")
    ends_at = _parse_end_time(raw.get("endsAt"))

    alert = Alert(
        status=status,
        labels=dict(labels),
        annotations={str(k): str(v) for k, v in annotations.items()},
        starts_at=starts_at,
        ends_at=ends_at,
        source=source,
        label_hash=label_hash(labels),
        received_at=now,
        source_fingerprint=raw.get("fingerprint"),
    )
    return replace(alert, quality_flags=quality_flags(alert.event_time, now))


def _parse_time(value: Any, field: str) -> datetime:
    if not isinstance(value, str):
        raise _Reject(f"missing or invalid {field}")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise _Reject(f"invalid {field}: {value!r}") from None
    if parsed.tzinfo is None:
        raise _Reject(f"{field} has no timezone: {value!r}")
    return parsed.astimezone(timezone.utc)


def _parse_end_time(value: Any) -> datetime | None:
    # Alertmanager 用 0001-01-01T00:00:00Z 表示"还没结束"
    if value is None or value == "":
        return None
    parsed = _parse_time(value, "endsAt")
    return None if parsed.year == 1 else parsed
