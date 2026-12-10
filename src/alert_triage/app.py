"""组装应用：管理数据库连接，注册各模块的路由。

启动：uvicorn alert_triage.app:create_app --factory
数据库路径取环境变量 ALERT_TRIAGE_DB，默认 alert_triage.db（已被 .gitignore 忽略）。
"""

import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request

from alert_triage.clock import Clock, SystemClock
from alert_triage.ingest.routes import build_router as build_ingest_router
from alert_triage.storage.alerts import AlertRepository
from alert_triage.storage.sqlite import connect


def create_app(db_path: str | None = None, clock: Clock | None = None) -> FastAPI:
    db_path = db_path or os.environ.get("ALERT_TRIAGE_DB", "alert_triage.db")
    clock = clock or SystemClock()

    # 连接必须在 lifespan 里创建：lifespan 和所有 async 接口运行在同一个事件循环线程，
    # 而 SQLite 连接不能跨线程使用。若在 create_app 里直接创建，调用 create_app 的线程
    # 不一定是处理请求的线程（测试客户端就不是）。
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        conn = connect(db_path)
        app.state.repo = AlertRepository(conn)
        yield
        conn.close()

    app = FastAPI(title="AlertTriage", lifespan=lifespan)
    app.include_router(build_ingest_router(clock))

    # 整个服务的健康状态，不属于某个模块，所以放在这里。
    @app.get("/health")
    async def health(request: Request):
        return {"status": "ok", "ingest": request.app.state.repo.counters_by_source()}

    return app
