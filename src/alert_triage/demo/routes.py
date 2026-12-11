"""演示页面和它用的场景时间表。

时间表由服务端渲染（生成器 + scaled()，和 `send --speed` 同一套），浏览器只负责按时把请求
POST 到真实的接入接口：告警照常走完整链路，页面里没有业务逻辑。
"""

from importlib.resources import files

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

from alert_triage.generators.catalog import SCENARIOS
from alert_triage.generators.files import scaled
from alert_triage.generators.scenario import render_body

router = APIRouter()
# flapping 要 90 分钟，不做实时演示，用 report 展示（Colin 的决定）；
# slow-burn-cascade 和 cascade 演示的是同一件事，列表保持短
LIVE = ("storm", "cascade", "cascade-reversed", "slow-burn")
MAX_SPEED = 100


@router.get("/demo", response_class=HTMLResponse)
async def page():
    return HTMLResponse(files("alert_triage.demo").joinpath("static/index.html").read_text(encoding="utf-8"))


@router.get("/demo/scenarios")
async def scenarios():
    result = []
    for name in LIVE:
        scenario = SCENARIOS[name]()
        result.append({"name": name, "description": scenario.description, "requests": len(scenario.steps),
                       "duration_seconds": scenario.steps[-1].at.total_seconds()})
    return {"scenarios": result}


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
