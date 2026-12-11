"""告警风暴：同一个服务的几百个 pod 同时报同一个告警。

模拟的是一次真实的大面积故障经过 Alertmanager 送过来的样子：
- pod 在 90 秒内陆续出问题，Alertmanager 按 batch_size 一组发 webhook；
- 接入是 at-least-once：一部分 webhook 30 秒后被原样重发一次（模拟超时重试）；
- 20 分钟后故障修复，所有 pod 陆续恢复，同样分组发 resolved（也会有重发）；
- 之后再跑 10 分钟，让 8c 静默期走完、事件关闭。

预期：只开 1 个事件；重发全部计为重复投递；守恒在中途和结束时都成立。
"""

import random
from datetime import timedelta

from alert_triage.generators.scenario import Scenario, Step, SyntheticAlert

SERVICE = "checkout-api"
ALERTNAME = "HighErrorRate"
SOURCE = "prom-storm"
RETRY_AFTER = timedelta(seconds=30)
RECOVER_AT = timedelta(minutes=20)


def storm(pods: int = 500, batch_size: int = 100, redeliver: float = 0.3, seed: int = 7) -> Scenario:
    """redeliver：每个 webhook 被重发一次的概率。同样的参数每次生成完全一样的场景。"""
    rng = random.Random(seed)
    # pod 名仿 Kubernetes 的 <deployment>-<replicaset>-<随机后缀>，全部是编的
    names = sorted({f"{SERVICE}-7d9f-{rng.getrandbits(32):08x}" for _ in range(pods)})
    starts = sorted((timedelta(seconds=rng.randrange(90)), name) for name in names)

    def labels(pod: str) -> dict[str, str]:
        return {"alertname": ALERTNAME, "service": SERVICE, "severity": "critical",
                "pod": pod, "instance": f"{pod}:8080"}

    steps: list[Step] = []

    def send(at: timedelta, alerts: list[SyntheticAlert]) -> None:
        steps.append(Step(at, "alertmanager", SOURCE, tuple(alerts)))
        if rng.random() < redeliver:
            steps.append(Step(at + RETRY_AFTER, "alertmanager", SOURCE, tuple(alerts)))

    for i in range(0, len(starts), batch_size):
        chunk = starts[i:i + batch_size]
        sent_at = chunk[-1][0] + timedelta(seconds=5)  # 组里最后一个出问题之后 5 秒发出
        send(sent_at, [SyntheticAlert("firing", labels(pod), start, summary="5xx rate above 5% for 5m")
                       for start, pod in chunk])

    for i in range(0, len(starts), batch_size):
        chunk = starts[i:i + batch_size]
        ended = RECOVER_AT + timedelta(seconds=i // batch_size * 10)
        send(ended, [SyntheticAlert("resolved", labels(pod), start, ended) for start, pod in chunk])

    steps.sort(key=lambda step: step.at)  # 重发可能晚于下一组，按时间排好
    return Scenario(
        name="storm",
        description=f"{len(names)} pods of {SERVICE} fire {ALERTNAME} within 90s, "
                    f"some webhooks are redelivered, all recover after 20 minutes",
        steps=tuple(steps),
        until=steps[-1].at + timedelta(minutes=10),
    )
