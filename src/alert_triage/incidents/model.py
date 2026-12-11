"""事件模型：状态、严重度、时间线条目。"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Literal

Status = Literal["open", "ack", "resolved"]

# 根目录第 7 条：只有这些转换合法，其他一律报错。resolved -> open 就是"重开"。
ALLOWED_TRANSITIONS: set[tuple[str, str]] = {
    ("open", "ack"),
    ("open", "resolved"),
    ("ack", "resolved"),
    ("resolved", "open"),
}

# 事件严重度统一用 P1–P4，从低到高排列（P1 最严重）。
SEVERITY_ORDER = ("P4", "P3", "P2", "P1")

# 告警 labels 里的 severity 来源各异：P1–P4 原样保留，Prometheus 常见的四个词按此转换。
# page / ticket 是上游燃烧率告警（SRE Workbook 的写法）的两个级别：要人立刻处理 / 工作时间处理。
_SEVERITY_ALIASES = {"critical": "P1", "high": "P2", "warning": "P3", "info": "P4",
                     "page": "P1", "ticket": "P3"}

# 缺失或不认识的值按 P3：宁可多提醒，不把真故障降成最低级（根目录第 5 条）。
DEFAULT_SEVERITY = "P3"


def normalize_severity(raw: str | None) -> tuple[str, bool]:
    """把告警的 severity 标签转成事件严重度，返回 (严重度, 是否识别)。

    大小写不敏感。未识别时返回 (DEFAULT_SEVERITY, False)，调用方在时间线注明原值。
    """
    value = (raw or "").strip()
    if value.upper() in SEVERITY_ORDER:
        return value.upper(), True
    if value.lower() in _SEVERITY_ALIASES:
        return _SEVERITY_ALIASES[value.lower()], True
    return DEFAULT_SEVERITY, False

SYSTEM = "system"  # 自动操作的 actor

# resolved 之后同一指纹再次触发，多久以内算"复发"（重开或关联），超过则是全新的事件。
# 默认值；correlate 从规则文件读取实际值。
DEFAULT_REOPEN_WINDOW = timedelta(minutes=30)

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
FLAPPING_PERSISTING = "flapping_persisting"  # 标记满过期时间仍在抖动：再提醒一次（根目录第 5 条）
AWAITING_MANUAL_RESOLVE = "awaiting_manual_resolve"
RECURRED_AS = "recurred_as"
# 二级关联（根目录第 4 条）
LINKED_TO_PARENT = "linked_to_parent"                # 子事件：挂到父事件 INC-x 下
CHILD_LINKED = "child_linked"                        # 父事件：挂入子事件 INC-y
SUSPECTED_UPSTREAM_ROOT = "suspected_upstream_root"  # 组的根：更上游的 INC-x 后开出，疑似根因，待确认（不换根）
POSSIBLE_ROOT_OF = "possible_root_of"                # 后开出的上游事件：可能是这些组的根因
COMMENTED = "commented"                              # 人单独写的一条评论（不伴随任何操作）
UNLINKED_FROM = "unlinked_from"                      # 子事件：被人从父事件 INC-x 下移出，重新独立
CHILD_UNLINKED = "child_unlinked"                    # 父事件：子事件 INC-y 被移出
# 人工拆分（根目录第 14 条）
SPLIT = "split"            # 原事件：部分成员移到了 INC-y
SPLIT_FROM = "split_from"  # 新事件：从 INC-x 拆出来（新事件的第一条，代替 opened：人工操作不通知）

# match_fingerprint 的四种结果：correlate 据此决定下一步
ACTIVE = "active"            # 有未关闭的事件 -> 归入
REOPEN = "reopen"            # 重开窗口内、未加锁的已关闭事件 -> 自动重开再归入
RECURRENCE = "recurrence"    # 重开窗口内、加锁的已关闭事件 -> 新建事件并互相注明
NEW = "new"                  # 没有事件，或已超过重开窗口 -> 新建事件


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


@dataclass(frozen=True)
class FingerprintMatch:
    kind: str  # ACTIVE / REOPEN / RECURRENCE / NEW
    incident: Incident | None = None  # NEW 时为 None；RECURRENCE 时是被复发的原事件
    # ACTIVE 且同一指纹有多个未关闭的事件（拆分过）时，列出全部，按开出先后；
    # incident 是最早的那个（原事件）。correlate 按成员选其中一个。只有一个时为空。
    candidates: tuple[Incident, ...] = ()
