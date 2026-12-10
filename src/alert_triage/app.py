"""组装应用：管理数据库连接和规则，注册各模块的路由。

启动：uvicorn alert_triage.app:create_app --factory
- 数据库路径取环境变量 ALERT_TRIAGE_DB，默认 alert_triage.db（已被 .gitignore 忽略）。
- 指纹规则文件取环境变量 ALERT_TRIAGE_RULES，默认 rules/fingerprint.toml。
- 关联规则文件取环境变量 ALERT_TRIAGE_CORRELATE_RULES，默认 rules/correlate.toml。
- 依赖图文件取环境变量 ALERT_TRIAGE_DEPENDENCIES，默认 rules/dependencies.toml。
"""

import os
from contextlib import asynccontextmanager, closing

from fastapi import FastAPI, Request

from alert_triage.clock import Clock, SystemClock
from alert_triage.correlate.dependencies import RuleBook as DependencyRuleBook
from alert_triage.correlate.rules import RuleBook as CorrelateRuleBook
from alert_triage.fingerprint.rules import RuleBook as FingerprintRuleBook
from alert_triage.ingest.routes import build_router as build_ingest_router
from alert_triage.rule_routes import router as rule_router
from alert_triage.rulebase import summarize
from alert_triage.storage.alerts import AlertRepository
from alert_triage.storage.rules import RuleHistoryRepository
from alert_triage.storage.sqlite import connect


def create_app(
    db_path: str | None = None,
    clock: Clock | None = None,
    rules_path: str | None = None,
    correlate_rules_path: str | None = None,
    dependencies_path: str | None = None,
) -> FastAPI:
    db_path = db_path or os.environ.get("ALERT_TRIAGE_DB", "alert_triage.db")
    rules_path = rules_path or os.environ.get("ALERT_TRIAGE_RULES", "rules/fingerprint.toml")
    correlate_rules_path = correlate_rules_path or os.environ.get(
        "ALERT_TRIAGE_CORRELATE_RULES", "rules/correlate.toml"
    )
    dependencies_path = dependencies_path or os.environ.get(
        "ALERT_TRIAGE_DEPENDENCIES", "rules/dependencies.toml"
    )
    clock = clock or SystemClock()
    # 规则在这里加载而不是在 lifespan 里：文件不合法（含版本号违规）时立刻失败，
    # 服务不会带着坏规则启动。对照版本历史要读库，这里单独开一个连接，用完就关。
    with closing(connect(db_path)) as conn:
        history = RuleHistoryRepository(conn)
        rulebooks = {
            "fingerprint": FingerprintRuleBook(rules_path, history, clock.now()),
            "correlate": CorrelateRuleBook(correlate_rules_path, history, clock.now()),
            "dependencies": DependencyRuleBook(dependencies_path, history, clock.now()),
        }

    # 连接必须在 lifespan 里创建：lifespan 和所有 async 接口运行在同一个事件循环线程，
    # 而 SQLite 连接不能跨线程使用。若在 create_app 里直接创建，调用 create_app 的线程
    # 不一定是处理请求的线程（测试客户端就不是）。
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        conn = connect(db_path)
        app.state.repo = AlertRepository(conn)
        app.state.rule_history = RuleHistoryRepository(conn)
        yield
        conn.close()

    app = FastAPI(title="AlertTriage", lifespan=lifespan)
    app.state.rulebooks = rulebooks
    app.state.clock = clock
    app.include_router(build_ingest_router(clock))
    app.include_router(rule_router)

    # 整个服务的健康状态，不属于某个模块，所以放在这里。
    @app.get("/health")
    async def health(request: Request):
        return {
            "status": "ok",
            "ingest": request.app.state.repo.counters_by_source(),
            "fingerprint_rules": summarize(request.app.state.rulebooks["fingerprint"].rules),
            "correlate_rules": summarize(request.app.state.rulebooks["correlate"].rules),
            "dependency_graph": summarize(request.app.state.rulebooks["dependencies"].rules),
        }

    return app
