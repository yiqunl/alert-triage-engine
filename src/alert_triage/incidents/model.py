"""事件模型：状态、严重度、时间线条目。"""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

Status = Literal["open", "ack", "resolved"]

# 根目录第 7 条：只有这些转换合法，其他一律报错。resolved -> open 就是"重开"。
ALLOWED_TRANSITIONS: set[tuple[str, str]] = {
    ("open", "ack"),
    ("open", "resolved"),
    ("ack", "resolved"),
    ("resolved", "open"),
}

# 严重度从低到高，与 ingest 的映射一致（P4 info、P3 warning、P2 high、P1 critical）
SEVERITY_ORDER = ("info", "warning", "high", "critical")

SYSTEM = "system"  # 自动操作的 actor

# 时间线条目类型
OPENED = "opened"
ALERTS_ATTACHED = "alerts_attached"
ESCALATED = "escalated"
ACKED = "acked"
RESOLVED = "resolved"
REOPENED = "reopened"
MANUAL_REOPEN = "manual_reopen"
RECOVERED = "recovered"
RECOVERY_CLEARED = "recovery_cleared"
FLAPPING_MARKED = "flapping_marked"
FLAPPING_CLEARED = "flapping_cleared"


class InvalidTransition(ValueError):
    """状态转换不在 ALLOWED_TRANSITIONS 里。"""


class IncidentLocked(RuntimeError):
    """自动逻辑试图改变被 manual_lock 锁住的事件的状态（根目录第 14 条）。"""


@dataclass(frozen=True)
class TimelineEntry:
    at: datetime  # 处理时间
    kind: str
    actor: str = SYSTEM
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Incident:
    fingerprint: str
    service: str
    alertname: str
    status: Status
    severity: str
    opened_at: datetime
    fingerprint_rule_id: str
    fingerprint_rule_version: int
    id: int | None = None  # 落库前为 None
    manual_lock: bool = False
    flapping: bool = False
    acked_at: datetime | None = None
    resolved_at: datetime | None = None
    recovered_at: datetime | None = None
    correlate_rule_id: str | None = None
    correlate_rule_version: int | None = None
    parent_id: int | None = None
    recurrence_of: int | None = None

    @property
    def display_id(self) -> str:
        return f"INC-{self.id}"
