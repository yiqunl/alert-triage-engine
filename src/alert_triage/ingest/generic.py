"""把 generic 格式（扁平 JSON，模拟自研监控系统）转换成内部告警。

请求体可以是单个对象，也可以是对象数组。字段映射：
  service -> labels.service        metric -> labels.alertname
  priority P1–P4 -> labels.severity    tags -> 合并进 labels（固定字段优先）
  message -> annotations.summary   event_id -> source_ref（只用于排查）
  state triggered/resolved -> status firing/resolved
  occurred_at（Unix 秒）-> 事件时间

generic 只提供"状态变化的时间"。resolved 时不知道故障何时开始，
所以 startsAt 和 endsAt 都填 occurred_at——只写确实知道的信息。
"""

from datetime import datetime, timezone
from typing import Any

from alert_triage.clock import Clock
from alert_triage.ingest.model import Alert, InvalidBody, Rejection
from alert_triage.ingest.quality import label_hash, quality_flags

PRIORITY_TO_SEVERITY = {"P1": "critical", "P2": "high", "P3": "warning", "P4": "info"}
STATE_TO_STATUS = {"triggered": "firing", "resolved": "resolved"}


def parse_generic(body: Any, source: str, clock: Clock) -> list[Alert | Rejection]:
    """逐条转换，返回结果与输入一一对应；单条有问题只拒绝这一条。"""
    if isinstance(body, dict):
        items = [body]
    elif isinstance(body, list):
        items = body
    else:
        raise InvalidBody("body must be an object or a list of objects")

    now = clock.now()
    results: list[Alert | Rejection] = []
    for index, raw in enumerate(items):
        try:
            results.append(_parse_item(raw, source, now))
        except _Reject as reject:
            results.append(Rejection(index=index, reason=str(reject)))
    return results


class _Reject(Exception):
    pass


def _parse_item(raw: Any, source: str, now: datetime) -> Alert:
    if not isinstance(raw, dict):
        raise _Reject("alert must be an object")

    service = _required_str(raw, "service")
    metric = _required_str(raw, "metric")

    priority = raw.get("priority")
    if priority not in PRIORITY_TO_SEVERITY:
        raise _Reject(f"priority must be one of {tuple(PRIORITY_TO_SEVERITY)}, got {priority!r}")
    state = raw.get("state")
    if state not in STATE_TO_STATUS:
        raise _Reject(f"state must be one of {tuple(STATE_TO_STATUS)}, got {state!r}")

    occurred_at = raw.get("occurred_at")
    # bool 是 int 的子类，要单独排除
    if isinstance(occurred_at, bool) or not isinstance(occurred_at, (int, float)):
        raise _Reject("occurred_at must be a Unix timestamp in seconds")
    try:
        event_time = datetime.fromtimestamp(occurred_at, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        raise _Reject(f"occurred_at out of range: {occurred_at!r}") from None

    tags = raw.get("tags") or {}
    if not isinstance(tags, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in tags.items()
    ):
        raise _Reject("tags must be an object of string values")

    # 固定字段放在后面，覆盖 tags 里的同名键：核心字段不能被随意的标签改掉
    labels = {
        **tags,
        "service": service,
        "alertname": metric,
        "severity": PRIORITY_TO_SEVERITY[priority],
    }
    message = raw.get("message")
    status = STATE_TO_STATUS[state]

    return Alert(
        status=status,
        labels=labels,
        annotations={"summary": str(message)} if message else {},
        starts_at=event_time,
        ends_at=event_time if status == "resolved" else None,
        source=source,
        label_hash=label_hash(labels),
        received_at=now,
        quality_flags=quality_flags(event_time, now),
        source_ref=str(raw["event_id"]) if raw.get("event_id") else None,
    )


def _required_str(raw: dict, field: str) -> str:
    value = raw.get(field)
    if not isinstance(value, str) or not value:
        raise _Reject(f"missing required field: {field}")
    return value
