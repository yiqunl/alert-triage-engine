"""级联故障：一个底层服务出问题，依赖它的服务跟着报警（根目录第 4 条）。

依赖链取自 rules/dependencies.toml：gateway -> checkout-api -> orders-db。
告警用 generic 格式（模拟另一套自研监控），所以场景同时覆盖了两种接入格式。

两个变体：
- root_first=True：orders-db 先报，checkout-api、gateway（两个节点）在 1 分钟内跟着报。
  预期一组事件，根是 orders-db，下游挂在它下面。
- root_first=False：顺序反过来，最下游的 gateway 先报，orders-db 最后才报（例如数据库的
  监控采集间隔更长）。预期不换根（re-root 不做）：各自开事件，时间线记"疑似更上游根因"。

两个变体都在 15 分钟后按同样的顺序恢复。
"""

from datetime import timedelta

from alert_triage.generators.scenario import Scenario, Step, SyntheticAlert

SOURCE = "legacy-monitor"
ROOT = "orders-db"
# (服务, 告警名, 级别, 节点)，按依赖链从底到顶
CHAIN = (
    ("orders-db", "ReplicationLagHigh", "critical", ("db-primary-01",)),
    ("checkout-api", "HighErrorRate", "high", ("checkout-node-01",)),
    ("gateway", "UpstreamTimeouts", "high", ("gw-node-01", "gw-node-02")),
)
GAP = timedelta(seconds=30)
RECOVER_AFTER = timedelta(minutes=15)


def cascade(root_first: bool = True) -> Scenario:
    order = CHAIN if root_first else tuple(reversed(CHAIN))
    steps: list[Step] = []
    for i, (service, alertname, severity, hosts) in enumerate(order):
        started = i * GAP
        ended = RECOVER_AFTER + i * GAP
        alerts = [
            {"alertname": alertname, "service": service, "severity": severity, "host": host}
            for host in hosts
        ]
        steps.append(Step(started + timedelta(seconds=5), "generic", SOURCE, tuple(
            SyntheticAlert("firing", labels, started, summary=f"{alertname} on {labels['host']}")
            for labels in alerts)))
        steps.append(Step(ended + timedelta(seconds=5), "generic", SOURCE, tuple(
            SyntheticAlert("resolved", labels, started, ended) for labels in alerts)))
    steps.sort(key=lambda step: step.at)
    first = "root cause first" if root_first else "most downstream first"
    return Scenario(
        name="cascade" if root_first else "cascade-reversed",
        description=f"{ROOT} fails and its dependents follow ({first}); all recover after 15 minutes",
        steps=tuple(steps),
        until=steps[-1].at + timedelta(minutes=15),
    )
