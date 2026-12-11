"""全链路风暴（反序到达）：最复杂的场景，风暴、级联、反序到达、燃烧率症状、无关干扰同时发生。

故障：底层数据集群 orders-db 在 0:00 出问题，整条链路跟着报警。但数据库的告警要"持续 3 分钟"
才触发（for: 3m），所以它**最后**才到；上层的错误率告警反而先到。依赖链取自
rules/dependencies.toml：gateway -> checkout-api -> orders-db。

时间线（相对场景开始，"发出"是请求到达本服务的时间）：
- 0:20 前后：gateway 的 40 个节点报 UpstreamTimeouts（Alertmanager，分批，部分 webhook 重发）；
- 0:30–0:40：checkout-api 的 300 个 pod 报 HighErrorRate（Alertmanager，分批，部分重发）；
- 1:00：checkout 的 SLO 快燃告警（上游算好的燃烧率，page），用户可感知的症状；
- 1:30：inventory-sync 一条不相关的告警（generic）：不在依赖图里，是干扰项；5 分钟后恢复；
- 3:00：orders-db 数据集群 3 个节点报 ReplicationLagHigh（generic），startsAt = 0:00，比谁都早；
- 15:00 起：自底向上恢复：orders-db，然后 checkout-api、gateway，最后燃烧率的短窗口。

预期（tests/scenario/test_cascade_storm.py 断言）：几百条告警只开 5 个事件；不换根，
orders-db 开出时前面三个事件只在时间线记"疑似更上游根因"；inventory-sync 和这条链无关；
重发全部计为重复投递，守恒在中途和结束时都成立。
一个看得到的局限：燃烧率告警带 service=checkout-api，按依赖图它也会被提示为 gateway 的
"疑似更上游根因"（gateway 依赖 checkout-api），虽然它其实是症状。引擎按 service 判断，
不区分症状告警和原因告警；确认由人来做。
所有名字都是编的。同样的参数每次生成完全一样的场景。
"""

import random
from datetime import timedelta

from alert_triage.generators.scenario import Scenario, Step, SyntheticAlert

AM_SOURCE = "prom-k8s"          # Alertmanager：gateway、checkout-api
SLO_SOURCE = "prom-slo"         # 燃烧率告警（和 slow-burn 同一个来源）
LEGACY_SOURCE = "legacy-monitor"  # generic：数据库和批处理
DB_NODES = ("orders-db-primary-01", "orders-db-replica-01", "orders-db-replica-02")
SEND_DELAY = timedelta(seconds=5)   # 一批里最后一个出问题之后多久发出
RETRY_AFTER = timedelta(seconds=30)
RECOVER_AT = timedelta(minutes=15)


def _s(seconds: float) -> timedelta:
    return timedelta(seconds=seconds)


def cascade_storm(gateway_nodes: int = 40, checkout_pods: int = 300, batch_size: int = 100,
                  redeliver: float = 0.3, seed: int = 11) -> Scenario:
    rng = random.Random(seed)
    steps: list[Step] = []

    def send(at: timedelta, fmt: str, source: str, alerts: list[SyntheticAlert], retry: bool = True) -> None:
        steps.append(Step(at, fmt, source, tuple(alerts)))
        if retry and rng.random() < redeliver:  # at-least-once：webhook 超时后原样重发
            steps.append(Step(at + RETRY_AFTER, fmt, source, tuple(alerts)))

    def storm(labels_of, names: list[str], first: float, spread: int, recover_from: timedelta, summary: str) -> None:
        """一层服务的风暴：在 first 秒后的 spread 秒内陆续出问题，分批发出；recover_from 起分批恢复。"""
        starts = sorted((_s(first + rng.randrange(spread)), name) for name in names)
        for i in range(0, len(starts), batch_size):
            chunk = starts[i:i + batch_size]
            send(chunk[-1][0] + SEND_DELAY, "alertmanager", AM_SOURCE,
                 [SyntheticAlert("firing", labels_of(name), start, summary=summary) for start, name in chunk])
        for i in range(0, len(starts), batch_size):
            chunk = starts[i:i + batch_size]
            ended = recover_from + _s(i // batch_size * 10)
            send(ended, "alertmanager", AM_SOURCE,
                 [SyntheticAlert("resolved", labels_of(name), start, ended) for start, name in chunk])

    # gateway：0:10–0:15 出问题（看到上游超时），0:20 前后发出；16:00 起恢复
    gateway = [f"gw-node-{n:02d}" for n in range(1, gateway_nodes + 1)]
    storm(lambda node: {"alertname": "UpstreamTimeouts", "service": "gateway", "severity": "high",
                        "instance": f"{node}:9100"},
          gateway, first=10, spread=5, recover_from=_s(16 * 60), summary="upstream timeouts above 2%")

    # checkout-api：0:20–0:35 出问题，分三批在 0:30–0:40 发出；15:30 起恢复
    pods = sorted({f"checkout-api-5c8b-{rng.getrandbits(32):08x}" for _ in range(checkout_pods)})
    storm(lambda pod: {"alertname": "HighErrorRate", "service": "checkout-api", "severity": "critical",
                       "pod": pod, "instance": f"{pod}:8080"},
          pods, first=20, spread=15, recover_from=_s(15 * 60 + 30), summary="5xx rate above 5% for 5m")

    # 燃烧率：上游算好的 1h 快燃 page（和 slow-burn 同样的 labels），0:30 起燃烧，1:00 发出，17:00 恢复
    burn = {"alertname": "ErrorBudgetBurn", "service": "checkout-api", "slo": "checkout-availability",
            "long": "1h", "short": "5m", "severity": "page"}
    send(_s(60), "alertmanager", SLO_SOURCE,
         [SyntheticAlert("firing", burn, _s(30), summary="error budget burning 14.4x over 1h")], retry=False)
    send(_s(17 * 60), "alertmanager", SLO_SOURCE,
         [SyntheticAlert("resolved", burn, _s(30), _s(17 * 60))], retry=False)

    # 干扰项：不在依赖图里的批处理，碰巧同时出问题，5 分钟后自己恢复
    batch = {"alertname": "JobFailed", "service": "inventory-sync", "severity": "warning", "host": "batch-01"}
    send(_s(90), "generic", LEGACY_SOURCE, [SyntheticAlert("firing", batch, _s(85), summary="nightly sync failed")],
         retry=False)
    send(_s(6 * 60 + 30), "generic", LEGACY_SOURCE, [SyntheticAlert("resolved", batch, _s(85), _s(6 * 60 + 30))],
         retry=False)

    # 根因：数据集群最早出问题（0:00），但告警持续 3 分钟才触发，最后才到；最先恢复
    db = [{"alertname": "ReplicationLagHigh", "service": "orders-db", "severity": "critical", "host": node}
          for node in DB_NODES]
    send(_s(180), "generic", LEGACY_SOURCE,
         [SyntheticAlert("firing", labels, _s(0), summary="replica lag above 30s for 3m") for labels in db],
         retry=False)
    send(RECOVER_AT, "generic", LEGACY_SOURCE,
         [SyntheticAlert("resolved", labels, _s(0), RECOVER_AT) for labels in db], retry=False)

    steps.sort(key=lambda step: step.at)
    return Scenario(
        name="cascade-storm",
        description=f"full-chain storm, most downstream first: the orders-db cluster fails, then "
                    f"{gateway_nodes} gateway nodes and {len(pods)} checkout-api pods alert before it does, "
                    f"plus an SLO burn and an unrelated batch job; all recover after 15 minutes",
        steps=tuple(steps),
        until=steps[-1].at + timedelta(minutes=15),
    )
