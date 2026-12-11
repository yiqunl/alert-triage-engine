"""事件的查询接口和人工操作接口。

- 查询：列表、详情（时间线、成员、子事件、通知）、最近的通知。
- 人工操作：ack、resolve、手动重开、拆分、人工挂接、解除挂接（根目录第 14 条：设 manual_lock，时间线记操作人，
  可选的 comment 记在同一条时间线里）。
- 单独评论：只追加一条时间线，不改事件、不加锁、不通知。
- RCA 草稿：Markdown，模板生成（incidents/rca.py）。

演示用，没有鉴权：操作人取请求体里的 actor。生产环境必须加鉴权（README 已写明）。
和接入、关联在同一个事件循环线程、共用同一个连接：接口是 async 的，同步执行，不会和关联交错。
"""

from dataclasses import asdict

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field, field_validator

from alert_triage.incidents import model as m
from alert_triage.incidents.model import Incident
from alert_triage.incidents.rca import RcaInput, draft
from alert_triage.storage.notifications import NotificationRecord

router = APIRouter()
STATUSES = ("open", "ack", "resolved")


class ManualAction(BaseModel):
    actor: str = Field(min_length=1, max_length=100)
    # 操作人对这次操作的说明（为什么 ack、怎么修好的……），记进这次操作的时间线条目
    comment: str | None = Field(default=None, max_length=1000)

    @field_validator("comment")
    @classmethod
    def _blank_is_none(cls, value: str | None) -> str | None:
        """去掉首尾空白；只有空白的当作没写。"""
        if value is None:
            return None
        return value.strip() or None


class CommentAction(BaseModel):
    """单独的评论：comment 必填（去首尾空白后不能为空）。"""
    actor: str = Field(min_length=1, max_length=100)
    comment: str = Field(max_length=1000)

    @field_validator("comment")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("comment must not be blank")
        return value


class Member(BaseModel):
    source: str
    label_hash: str


class LinkAction(ManualAction):
    parent_id: int


class SplitAction(ManualAction):
    members: list[Member] = Field(max_length=10000)


def _incident(incident: Incident) -> dict:
    data = asdict(incident)
    for key, value in data.items():
        if hasattr(value, "isoformat"):
            data[key] = value.isoformat()
    return {"display_id": incident.display_id, **data}


def _get(request: Request, incident_id: int) -> Incident:
    incident = request.app.state.incidents.get(incident_id)
    if incident is None:
        raise HTTPException(status_code=404, detail=f"INC-{incident_id} not found")
    return incident


@router.get("/incidents")
async def list_incidents(request: Request, status: str | None = None, service: str | None = None,
                         limit: int = 100):
    if status is not None and status not in STATUSES:
        raise HTTPException(status_code=422, detail=f"status must be one of {STATUSES}")
    if not 1 <= limit <= 1000:
        raise HTTPException(status_code=422, detail="limit must be between 1 and 1000")
    incidents = request.app.state.incidents.search(status=status, service=service, limit=limit)
    return {"incidents": [_incident(i) for i in incidents]}


@router.get("/incidents/{incident_id}")
async def incident_detail(request: Request, incident_id: int):
    state = request.app.state
    incident = _get(request, incident_id)
    return {
        "incident": _incident(incident),
        "timeline": [{"at": e.at.isoformat(), "kind": e.kind, "actor": e.actor, "detail": e.detail}
                     for e in state.incidents.timeline(incident_id)],
        "members": state.repo.members(incident_id),
        "children": [c.display_id for c in state.incidents.children(incident_id)],
        "notifications": [_notification(n) for n in state.notifications.for_incident(incident_id)],
    }


def _notification(n: NotificationRecord) -> dict:
    return {"incident": f"INC-{n.incident_id}", "at": n.at.isoformat(), "kind": n.kind, "outcome": n.outcome,
            "level": n.level, "teams": list(n.teams), "message": n.message, "suppress_reason": n.suppress_reason}


@router.get("/notifications")
async def recent_notifications(request: Request, limit: int = 50):
    """最近的通知决定（发出和抑制），新的在前。"""
    if not 1 <= limit <= 1000:
        raise HTTPException(status_code=422, detail="limit must be between 1 and 1000")
    return {"notifications": [_notification(n) for n in request.app.state.notifications.recent(limit)]}


def _manual(request: Request, incident_id: int, action: str, body: ManualAction) -> dict:
    state = request.app.state
    incident = _get(request, incident_id)
    operation = {"ack": state.incident_service.ack, "resolve": state.incident_service.resolve,
                 "reopen": state.incident_service.manual_reopen}[action]
    try:
        updated = operation(incident, actor=body.actor, now=state.clock.now(), comment=body.comment)
    except m.InvalidTransition as error:
        # 409：请求本身没问题，但和事件当前的状态冲突（例如 ack 一个已关闭的事件）
        raise HTTPException(status_code=409, detail=str(error)) from None
    return {"incident": _incident(updated)}


@router.post("/incidents/{incident_id}/ack")
async def ack(request: Request, incident_id: int, body: ManualAction):
    return _manual(request, incident_id, "ack", body)


@router.post("/incidents/{incident_id}/resolve")
async def resolve(request: Request, incident_id: int, body: ManualAction):
    return _manual(request, incident_id, "resolve", body)


@router.post("/incidents/{incident_id}/reopen")
async def reopen(request: Request, incident_id: int, body: ManualAction):
    return _manual(request, incident_id, "reopen", body)


@router.post("/incidents/{incident_id}/split")
async def split(request: Request, incident_id: int, body: SplitAction):
    """把选中的成员移到一个新事件。成员从详情接口的 members 里选（source + label_hash）。"""
    state = request.app.state
    incident = _get(request, incident_id)
    members = {(x.source, x.label_hash) for x in body.members}
    try:
        new = state.incident_service.split(incident, members, state.repo, actor=body.actor, now=state.clock.now(),
                                           comment=body.comment)
    except m.InvalidTransition as error:
        raise HTTPException(status_code=409, detail=str(error)) from None
    except ValueError as error:
        # 选的成员不对（空、不属于这个事件、全部）：请求本身有问题
        raise HTTPException(status_code=422, detail=str(error)) from None
    return {"incident": _incident(state.incidents.get(incident_id)), "split": _incident(new)}


@router.post("/incidents/{incident_id}/comment")
async def comment(request: Request, incident_id: int, body: CommentAction):
    """单独加一条评论，不伴随任何操作。任何状态都可以；不改事件、不加锁、不通知。"""
    state = request.app.state
    incident = _get(request, incident_id)
    entry = state.incident_service.comment(incident, actor=body.actor, now=state.clock.now(), comment=body.comment)
    return {"incident": _incident(incident),
            "entry": {"at": entry.at.isoformat(), "kind": entry.kind, "actor": entry.actor, "detail": entry.detail}}


@router.post("/incidents/{incident_id}/unlink")
async def unlink(request: Request, incident_id: int, body: ManualAction):
    """把这个子事件从父事件下移出，重新独立（挂错了的撤回）。它的团队会收到一张 ticket。"""
    state = request.app.state
    child = _get(request, incident_id)
    parent_id = child.parent_id
    try:
        unlinked = state.incident_service.unlink(child, actor=body.actor, now=state.clock.now(), comment=body.comment)
    except m.InvalidTransition as error:
        raise HTTPException(status_code=409, detail=str(error)) from None
    return {"incident": _incident(unlinked), "former_parent": _incident(state.incidents.get(parent_id))}


@router.post("/incidents/{incident_id}/link")
async def link(request: Request, incident_id: int, body: LinkAction):
    """把这个组的根挂到 parent_id 下：人工确认疑似更上游根因（不做 re-root 的补充）。"""
    state = request.app.state
    child, parent = _get(request, incident_id), _get(request, body.parent_id)
    graph = state.rulebooks["dependencies"].graph
    try:
        linked = state.incident_service.manual_link(
            child, parent, in_graph=parent.service in graph.upstream_of(child.service),
            graph_version=graph.version, actor=body.actor, now=state.clock.now(), comment=body.comment)
    except m.InvalidTransition as error:
        raise HTTPException(status_code=409, detail=str(error)) from None
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from None
    return {"incident": _incident(linked), "parent": _incident(state.incidents.get(parent.id))}


@router.get("/incidents/{incident_id}/rca", response_class=PlainTextResponse)
async def rca(request: Request, incident_id: int):
    """RCA 草稿（Markdown）。随时可以取：没关闭的事件也能看到到目前为止的草稿。"""
    state = request.app.state
    incident = _get(request, incident_id)
    text = draft(RcaInput(
        incident=incident,
        timeline=state.incidents.timeline(incident_id),
        summary=state.repo.incident_summary(incident_id),
        members=state.repo.members(incident_id),
        children=state.incidents.children(incident_id),
        notifications=state.notifications.for_incident(incident_id),
        now=state.clock.now(),
    ))
    return PlainTextResponse(text, media_type="text/markdown; charset=utf-8")
