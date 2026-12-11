"""组装应用：管理数据库连接和规则，注册各模块的路由。

启动：uvicorn alert_triage.app:create_app --factory
- 数据库路径取环境变量 ALERT_TRIAGE_DB，默认 alert_triage.db（已被 .gitignore 忽略）。
- 指纹规则文件取环境变量 ALERT_TRIAGE_RULES，默认 rules/fingerprint.toml。
- 关联规则文件取环境变量 ALERT_TRIAGE_CORRELATE_RULES，默认 rules/correlate.toml。
- 依赖图文件取环境变量 ALERT_TRIAGE_DEPENDENCIES，默认 rules/dependencies.toml。
- 团队归属文件取环境变量 ALERT_TRIAGE_TEAMS，默认 rules/teams.toml。
- 通知输出文件（JSONL）取环境变量 ALERT_TRIAGE_NOTIFICATIONS；不设就只记表和日志。
- 演示页面的"清空数据"取环境变量 ALERT_TRIAGE_DEMO_RESET（1 / true / yes 打开），默认关闭；
  docker-compose.yml 里打开（Compose 是演示部署）。生产环境绝不能打开：所有接口都没有鉴权。

关联在后台循环里进行（correlate/runner.py），和接入在同一个事件循环线程、共用同一个连接。
correlate_interval 是队列空闲时的轮询间隔（秒）；测试传 None 关掉后台循环，直接调用
app.state.runner.step()，配合 FakeClock 保持确定性（测试里不 sleep）。
"""

import asyncio
import os
from contextlib import asynccontextmanager, closing, suppress

from fastapi import FastAPI, Request

from alert_triage.clock import Clock, SystemClock
from alert_triage.correlate.dependencies import RuleBook as DependencyRuleBook
from alert_triage.correlate.engine import CorrelationEngine
from alert_triage.correlate.rules import RuleBook as CorrelateRuleBook
from alert_triage.correlate.runner import CorrelationRunner
from alert_triage.fingerprint.rules import RuleBook as FingerprintRuleBook
from alert_triage.ingest.rate import IngestRate
from alert_triage.notify.notifier import Notifier
from alert_triage.notify.teams import RuleBook as TeamsRuleBook
from alert_triage.api.routes import router as api_router
from alert_triage.demo.routes import router as demo_router
from alert_triage.incidents.service import IncidentService
from alert_triage.ingest.routes import build_router as build_ingest_router
from alert_triage.rule_routes import router as rule_router
from alert_triage.rulebase import summarize
from alert_triage.storage.alerts import CONSERVATION_PARTS, AlertRepository
from alert_triage.storage.demo import DemoDataRepository
from alert_triage.storage.incidents import IncidentRepository
from alert_triage.storage.notifications import NotificationRepository
from alert_triage.storage.rules import RuleHistoryRepository
from alert_triage.storage.sqlite import connect


def create_app(
    db_path: str | None = None,
    clock: Clock | None = None,
    rules_path: str | None = None,
    correlate_rules_path: str | None = None,
    dependencies_path: str | None = None,
    teams_path: str | None = None,
    notifications_path: str | None = None,
    correlate_interval: float | None = 0.2,
    demo_reset: bool | None = None,
) -> FastAPI:
    db_path = db_path or os.environ.get("ALERT_TRIAGE_DB", "alert_triage.db")
    rules_path = rules_path or os.environ.get("ALERT_TRIAGE_RULES", "rules/fingerprint.toml")
    correlate_rules_path = correlate_rules_path or os.environ.get(
        "ALERT_TRIAGE_CORRELATE_RULES", "rules/correlate.toml"
    )
    dependencies_path = dependencies_path or os.environ.get(
        "ALERT_TRIAGE_DEPENDENCIES", "rules/dependencies.toml"
    )
    teams_path = teams_path or os.environ.get("ALERT_TRIAGE_TEAMS", "rules/teams.toml")
    notifications_path = notifications_path or os.environ.get("ALERT_TRIAGE_NOTIFICATIONS")
    if demo_reset is None:
        demo_reset = os.environ.get("ALERT_TRIAGE_DEMO_RESET", "").strip().lower() in ("1", "true", "yes")
    clock = clock or SystemClock()
    # 规则在这里加载而不是在 lifespan 里：文件不合法（含版本号违规）时立刻失败，
    # 服务不会带着坏规则启动。对照版本历史要读库，这里单独开一个连接，用完就关。
    with closing(connect(db_path)) as conn:
        history = RuleHistoryRepository(conn)
        rulebooks = {
            "fingerprint": FingerprintRuleBook(rules_path, history, clock.now()),
            "correlate": CorrelateRuleBook(correlate_rules_path, history, clock.now()),
            "dependencies": DependencyRuleBook(dependencies_path, history, clock.now()),
            "teams": TeamsRuleBook(teams_path, history, clock.now()),
        }

    # 连接必须在 lifespan 里创建：lifespan 和所有 async 接口运行在同一个事件循环线程，
    # 而 SQLite 连接不能跨线程使用。若在 create_app 里直接创建，调用 create_app 的线程
    # 不一定是处理请求的线程（测试客户端就不是）。
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        conn = connect(db_path)
        app.state.repo = AlertRepository(conn)
        app.state.rule_history = RuleHistoryRepository(conn)
        app.state.demo_data = DemoDataRepository(conn)  # 演示的"清空数据"，开关关着时不会被调用
        engine = CorrelationEngine(conn, rulebooks, clock)
        engine.recover()  # 上次没处理完的告警（崩溃、停机）重新入队
        app.state.engine = engine
        notifier = Notifier(conn, rulebooks["teams"], clock, notifications_path)
        app.state.notifications = NotificationRepository(conn)
        app.state.incidents = IncidentRepository(conn)
        app.state.incident_service = IncidentService(app.state.incidents)
        app.state.runner = CorrelationRunner(engine, notifier, clock)
        task = None
        if correlate_interval is not None:
            task = asyncio.create_task(app.state.runner.run(correlate_interval))
        yield
        if task is not None:
            # 取消发生在 await 处，正在执行的一片（同步代码）一定会做完，不会留下半个事务
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        conn.close()

    app = FastAPI(title="AlertTriage", lifespan=lifespan)
    app.state.rulebooks = rulebooks
    app.state.clock = clock
    app.state.demo_reset = demo_reset
    app.state.ingest_rate = IngestRate(clock)
    app.include_router(build_ingest_router(clock))
    app.include_router(rule_router)
    app.include_router(api_router)
    app.include_router(demo_router)

    # 整个服务的健康状态，不属于某个模块，所以放在这里。
    @app.get("/health")
    async def health(request: Request):
        state = request.app.state
        engine, repo = state.engine, state.repo
        age = engine.oldest_queued_age()
        conservation = repo.conservation()
        # 守恒（根目录第 16 条）：每次都按库重新统计（扫一遍 alerts 表，demo 规模足够）
        conservation["balanced"] = conservation["received"] == sum(
            conservation[part] for part in CONSERVATION_PARTS
        )
        return {
            "status": "ok",
            "ingest_rate_per_second": round(state.ingest_rate.per_second(), 2),
            "correlate": {
                "queue_depth": engine.queue_depth,
                # 关联延迟：队列里等得最久的一项已经等了多久（秒）
                "oldest_queued_seconds": None if age is None else round(age.total_seconds(), 3),
                "held_fingerprints": engine.held_fingerprints,
                "errors": state.runner.errors,
                "suppressed_by_reason": repo.suppressed_by_reason(),
            },
            "conservation": conservation,
            "notify": {
                "sent_by_level": state.notifications.sent_by_level(),
                # 被降噪规则抑制的通知，按原因（根目录第 5 条：抑制始终可见）
                "suppressed_by_reason": state.notifications.suppressed_by_reason(),
            },
            "ingest": repo.counters_by_source(),
            "fingerprint_rules": summarize(request.app.state.rulebooks["fingerprint"].rules),
            "correlate_rules": summarize(request.app.state.rulebooks["correlate"].rules),
            "dependency_graph": summarize(request.app.state.rulebooks["dependencies"].rules),
            "teams": summarize(request.app.state.rulebooks["teams"].rules),
        }

    return app
