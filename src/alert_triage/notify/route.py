"""路由决定：事件时间线上的一条变化 -> 通知哪个团队、什么级别，或者被抑制（及原因）。

纯函数，不读库、不写文件：输入时间线条目、事件当前的状态、团队归属和几项上下文
（谁 ack 的、之前通知过哪些团队），输出一个决定。只通知到团队（Colin 的决定），
团队里具体叫谁是值班系统的事。通知器（N2）负责按顺序喂给它并记录结果。

级别：P1、P2 -> page（叫人）；P3 -> ticket（工作时间处理）；P4 -> info（发到群里，不叫人）。
策略（Colin 逐条确认，见 notify/CLAUDE.md 的表）：
- 子事件（有 parent_id）只发 info 给自己的 owner，父事件只 page 一次（根目录第 4 条）；
- flapping 的事件，之后的重开、升级不通知，记为抑制（8d）；
- 静默期内再次 firing 不通知，记为抑制（8c）；
- 抑制有期限：flapping 持续超过过期时间，按事件本身的级别再提醒一次（第 5 条）。
"""

from dataclasses import dataclass

from alert_triage.incidents import model as m
from alert_triage.incidents.model import Incident, TimelineEntry
from alert_triage.notify.teams import Teams

PAGE, TICKET, INFO = "page", "ticket", "info"
_RANK = {INFO: 0, TICKET: 1, PAGE: 2}
_LEVEL_FOR_SEVERITY = {"P1": PAGE, "P2": PAGE, "P3": TICKET, "P4": INFO}

# 抑制的原因（/health 按原因计数，根目录第 5 条）
CHILD = "child_of_parent"           # 父事件已经 page 过，子事件不再叫人
FLAPPING = "flapping"               # 8d：标记 flapping 后的反复
QUIET_PERIOD = "flap_in_quiet_period"  # 8c：静默期内再次 firing


@dataclass(frozen=True)
class Notify:
    level: str
    teams: tuple[str, ...]
    message: str


@dataclass(frozen=True)
class Suppress:
    reason: str


Decision = Notify | Suppress | None  # None：这类变化本来就不需要通知，不算抑制


def level_for(severity: str) -> str:
    return _LEVEL_FOR_SEVERITY[severity]


def route(
    entry: TimelineEntry,
    incident: Incident,
    teams: Teams,
    *,
    acked_by: str | None = None,
    notified: tuple[str, ...] = (),
) -> Decision:
    """按事件**处理时的当前状态**判断（例如开事件和挂到父事件在同一个事务里，
    处理 opened 时 parent_id 已经有了，子事件因此只发 info）。"""
    owner = (teams.team_for(incident.service),)
    name = f"{incident.display_id} {incident.service} {incident.alertname} {incident.severity}"
    child = incident.parent_id is not None
    kind = entry.kind

    if kind == m.OPENED:
        if child:
            return Notify(INFO, owner, f"{name} opened under INC-{incident.parent_id} (root cause is handled there)")
        if (entry.detail.get("aggregation") or {}).get("trigger") == "hold":
            return Notify(TICKET, owner, f"{name} opened: one member kept firing past hold_minutes")
        return Notify(level_for(incident.severity), owner, f"{name} opened")

    if kind == m.ESCALATED:
        if child:
            return Suppress(CHILD)
        if incident.flapping:
            return Suppress(FLAPPING)
        before, after = level_for(entry.detail["from"]), level_for(entry.detail["to"])
        if _RANK[after] > _RANK[before]:
            return Notify(after, owner, f"{name} escalated from {entry.detail['from']}")
        return None  # 级别变了但通知渠道没变：没有新的人需要叫

    if kind == m.REOPENED:
        if incident.flapping:
            return Suppress(FLAPPING)
        if child:
            return Notify(INFO, owner, f"{name} reopened under INC-{incident.parent_id}")
        return Notify(level_for(incident.severity), owner, f"{name} reopened")

    if kind == m.RECOVERY_CLEARED:
        return Suppress(QUIET_PERIOD)

    if kind == m.FLAPPING_MARKED:
        return Notify(INFO, owner, f"{name} is flapping; further changes will not notify")

    if kind == m.FLAPPING_PERSISTING:
        level = INFO if child else level_for(incident.severity)
        return Notify(level, owner, f"{name} still flapping ({entry.detail.get('firings')} firings since marked)")

    if kind == m.AWAITING_MANUAL_RESOLVE:
        by = f" (acked by {acked_by})" if acked_by else ""
        return Notify(TICKET, owner, f"{name} recovered{by}; please confirm and resolve it")

    if kind == m.RESOLVED:
        return Notify(INFO, notified, f"{name} resolved") if notified else None

    if kind == m.UNLINKED_FROM:
        # 挂着的时候它的升级被压住了（子事件不叫人）；被人移出后要让它的团队知道"现在归你们负责"。
        # 固定 ticket（Colin 的决定）：这是人的操作，不看级别、也不受 flapping 抑制
        return Notify(TICKET, owner, f"{name} was unlinked from INC-{entry.detail['parent']} by {entry.actor}; "
                                     f"it is now handled on its own")

    if kind == m.SUSPECTED_UPSTREAM_ROOT:
        return Notify(INFO, owner, f"{name}: INC-{entry.detail['incident']} on {entry.detail['service']} "
                                   f"may be the upstream root cause; please confirm")

    # 其余（acked、alerts_attached、recovered、child_linked、child_unlinked、commented、possible_root_of、人工操作……）不通知。
    # child_linked：父事件只 page 一次；possible_root_of：新事件的 opened 已经通知过它的 owner。
    return None
