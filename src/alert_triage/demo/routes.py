"""演示页面和它用的场景时间表。

时间表由服务端渲染（生成器 + scaled()，和 `send --speed` 同一套），浏览器只负责按时把请求
POST 到真实的接入接口：告警照常走完整链路，页面里没有业务逻辑。
"""

import logging
from importlib.resources import files

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from alert_triage.generators.catalog import SCENARIOS
from alert_triage.generators.files import scaled
from alert_triage.generators.scenario import render_body
from alert_triage.ingest.rate import IngestRate

log = logging.getLogger(__name__)
router = APIRouter()
# flapping 要 90 分钟，不做实时演示，用 report 展示（Colin 的决定）；
# slow-burn-cascade 和 cascade 演示的是同一件事，列表保持短
LIVE = ("storm", "cascade", "cascade-reversed", "cascade-storm", "slow-burn")

# 给评审看的：每个场景测的是什么（对应哪条设计规则）、在页面上看哪里。
# 放在 demo 里而不是生成器里：说的是页面上的东西（Group 列、通知流、守恒面板……）。
# 每一句都要和场景测试（tests/scenario）断言的结果一致，不能比引擎实际做的多。
PURPOSES = {
    "storm": {
        "purpose": "Noise reduction under an alert storm: the fingerprint groups 500 pods into one incident, "
                   "idempotency drops redelivered webhooks, and backpressure keeps ingest up while "
                   "correlation catches up.",
        "look_for": "One incident with 500 members and a single page. Conservation counts every redelivery "
                    "as a duplicate and stays balanced; the correlation queue drains back to 0.",
    },
    "cascade": {
        "purpose": "Cascade correlation: the static dependency graph links failing dependents under the most "
                   "upstream failing service, so the root cause pages once.",
        "look_for": "checkout-api and gateway appear as children of orders-db. Notifications: one page for "
                    "orders-db, informational messages to the children's own teams. The root closes only "
                    "after its children.",
    },
    "cascade-reversed": {
        "purpose": "No re-rooting: when the upstream alert arrives last, the engine does not move incidents "
                   "that already exist. It notes the suspected root cause and leaves the decision to a person.",
        "look_for": "Three separate incidents, each paging once (the cost of not re-rooting). The downstream "
                    "timelines note a suspected upstream root and their teams are asked to confirm. Open one, "
                    "pick orders-db under \"Confirm a root cause\" and link it.",
    },
    "cascade-storm": {
        "purpose": "The hardest case, everything at once: storms on two layers, a cascade whose root cause "
                   "alerts last, an SLO burn symptom and an unrelated failure. Noise reduction, no re-rooting "
                   "and conservation have to hold together.",
        "look_for": "About 870 deliveries become 5 incidents and Conservation stays balanced. When orders-db "
                    "opens last, the gateway, checkout-api and burn incidents note it as the suspected root; "
                    "inventory-sync is left alone. Link the three under orders-db to finish the story. Each "
                    "of the four on the chain pages once, and gateway is also asked about checkout-api and the "
                    "burn alert, because the engine judges by service.",
    },
    "slow-burn": {
        "purpose": "SLO burn-rate alerts computed upstream: the 6h slow-burn ticket and the 1h fast-burn page "
                   "for the same SLO join one incident instead of two.",
        "look_for": "One incident opened at P3 (a ticket), escalated to P1 when the fast burn arrives, which "
                    "pages. It closes after both windows recover.",
    },
}
MAX_SPEED = 100


@router.get("/demo", response_class=HTMLResponse)
async def page():
    return HTMLResponse(files("alert_triage.demo").joinpath("static/index.html").read_text(encoding="utf-8"))


class ResetAction(BaseModel):
    actor: str = Field(min_length=1, max_length=100)


@router.get("/demo/scenarios")
async def scenarios(request: Request):
    result = []
    for name in LIVE:
        scenario = SCENARIOS[name]()
        result.append({"name": name, "description": scenario.description, "requests": len(scenario.steps),
                       "duration_seconds": scenario.steps[-1].at.total_seconds(), **PURPOSES[name]})
    # 页面据此决定是否显示"清空数据"按钮
    return {"scenarios": result, "reset_enabled": request.app.state.demo_reset}


@router.post("/demo/reset")
async def reset(request: Request, body: ResetAction):
    """清空演示数据，从空库重新开始。只有 ALERT_TRIAGE_DEMO_RESET 打开时才存在（否则 404）。

    库：一个事务清空告警、事件、时间线、通知和接入计数，规则版本历史保留（storage/demo.py）。
    内存：关联队列、待定指纹、接入速率、错误计数一起清零，/health 归零且守恒仍然成立。
    和关联循环在同一个线程、同步执行，不会清到一半又有告警被处理。
    """
    state = request.app.state
    if not state.demo_reset:
        raise HTTPException(status_code=404, detail="Not Found")
    deleted = state.demo_data.reset()
    state.engine.forget()
    state.runner.errors = 0
    state.ingest_rate = IngestRate(state.clock)
    log.warning("demo data reset by %s: %s", body.actor, deleted)
    return {"reset_by": body.actor, "deleted": deleted}


@router.get("/demo/scenarios/{name}")
async def schedule(request: Request, name: str, speed: float = 20):
    """以"现在"为起点渲染整个场景：每一步什么时候发（相对开始的秒数）、发到哪、请求体。"""
    if name not in LIVE:
        raise HTTPException(status_code=404, detail=f"unknown live scenario {name!r}; choose from {LIVE}")
    if not 1 <= speed <= MAX_SPEED:
        raise HTTPException(status_code=422, detail=f"speed must be between 1 and {MAX_SPEED}")
    scenario = scaled(SCENARIOS[name](), speed)
    start = request.app.state.clock.now()
    steps = []
    for step in scenario.steps:
        path, body = render_body(step, start)
        steps.append({"at_seconds": round(step.at.total_seconds(), 3), "path": path, "body": body})
    return {"name": name, "speed": speed, "steps": steps}
