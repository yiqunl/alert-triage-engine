"""接入接口。两种格式只在"转换"这一步不同，之后走同一套落库逻辑。

状态码约定（Alertmanager 收到 5xx 会重试）：
- 200：请求处理完成，单条告警的接收 / 重复 / 拒绝写在响应里；
  不能因为个别坏告警返回错误码，否则发送方会把好的告警一起重发。
- 400：整个请求体无法识别，重试也没用。
- 500：落库失败，让发送方重试。整个请求一个事务，失败时一条都没写入；
  幂等也保证重试安全。
"""

import json
from typing import Any, Callable

from fastapi import APIRouter, HTTPException, Query, Request

from alert_triage.clock import Clock
from alert_triage.fingerprint.compute import fingerprint
from alert_triage.ingest.alertmanager import parse_webhook
from alert_triage.ingest.generic import parse_generic
from alert_triage.ingest.model import Alert, InvalidBody, Rejection
from alert_triage.storage.alerts import AlertRepository

Parser = Callable[[Any, str, Clock], list[Alert | Rejection]]


def build_router(clock: Clock) -> APIRouter:
    router = APIRouter()

    # async def：所有请求在同一个事件循环线程里执行，共用 app.state 上的一个 SQLite 连接。
    # SQLite 本来只允许一个写入者，这样不损失并发能力，代码也最简单。
    @router.post("/alerts/alertmanager")
    async def ingest_alertmanager(request: Request, source: str = Query(min_length=1)):
        return await _ingest(request, source, parse_webhook, clock)

    @router.post("/alerts/generic")
    async def ingest_generic(request: Request, source: str = Query(min_length=1)):
        return await _ingest(request, source, parse_generic, clock)

    return router


async def _ingest(request: Request, source: str, parse: Parser, clock: Clock) -> dict:
    repo: AlertRepository = request.app.state.repo
    # 整个请求用同一份规则：处理中途重新加载规则，也不会让同一批告警用上两套规则
    rules = request.app.state.rulebooks["fingerprint"].rules
    try:
        body = json.loads(await request.body())
        parsed = parse(body, source, clock)
    except (json.JSONDecodeError, InvalidBody) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None

    # 整个请求一个事务落库（见 AlertRepository.save_batch）：要么全部落库，要么返回 500 让发送方重试
    alerts = [item for item in parsed if isinstance(item, Alert)]
    pairs = [(alert, fingerprint(alert, rules)) for alert in alerts]
    saved = repo.save_batch(source, pairs, rejected=len(parsed) - len(alerts))

    # 落库已提交，再交给关联引擎：只是放进内存队列（按指纹合并），不拖慢响应。
    # 重复投递和被拒绝的不交给下游（根目录第 2 条）。在这两步之间崩溃也不丢：重启时 recover() 会重新入队。
    engine = request.app.state.engine
    for (_, result), outcome in zip(pairs, saved):
        if outcome == "accepted":
            engine.submit(result.fingerprint)
    request.app.state.ingest_rate.record(len(parsed))
    outcomes = iter(saved)

    # 按请求里的原顺序给出每条的结果；outcomes 与 alerts 一一对应、顺序相同
    results = []
    for index, item in enumerate(parsed):
        if isinstance(item, Rejection):
            results.append({"index": index, "outcome": "rejected", "reason": item.reason})
        else:
            results.append({"index": index, "outcome": next(outcomes)})
    return {"results": results}
