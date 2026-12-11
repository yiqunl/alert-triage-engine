"""抖动：同一条告警反复 firing、很快恢复，周而复始。

典型来源是阈值设在指标正常波动范围内的告警（例如磁盘延迟在阈值上下徘徊）。
每一轮是一次新的故障（新的 startsAt），不是重发，所以接入不会去重，要靠 8c、8d 降噪：
- 恢复后不到 quiet_minutes 又 firing：事件不关闭，只记 flap（8c）；
- 30 分钟内 firing 3 次：事件标记 flapping，之后的反复不通知（8d）；
- 标记 60 分钟后仍在抖：提醒一次（抑制保险，根目录第 5 条）；
- 停止抖动后：静默期满关闭事件，一个窗口后取消标记。
"""

from datetime import timedelta

from alert_triage.generators.scenario import Scenario, Step, SyntheticAlert

SERVICE = "orders-db"
ALERTNAME = "DiskLatencyHigh"
SOURCE = "prom-flap"


def flapping(
    period: timedelta = timedelta(minutes=5),
    firing_for: timedelta = timedelta(minutes=1),
    duration: timedelta = timedelta(minutes=90),
) -> Scenario:
    """每 period 开始一轮：firing，firing_for 之后恢复；一共持续 duration。没有随机成分。"""
    labels = {"alertname": ALERTNAME, "service": SERVICE, "severity": "warning",
              "instance": "orders-db-0:9100", "device": "nvme0n1"}
    steps: list[Step] = []
    start = timedelta(0)
    while start < duration:
        ended = start + firing_for
        # Alertmanager 在故障开始后约 10 秒发出 firing，恢复后约 10 秒发出 resolved
        steps.append(Step(start + timedelta(seconds=10), "alertmanager", SOURCE, (
            SyntheticAlert("firing", labels, start, summary="p99 disk latency above 50ms"),)))
        steps.append(Step(ended + timedelta(seconds=10), "alertmanager", SOURCE, (
            SyntheticAlert("resolved", labels, start, ended),)))
        start += period
    return Scenario(
        name="flapping",
        description=f"{ALERTNAME} on {SERVICE} fires every {_minutes(period)} and recovers after "
                    f"{_minutes(firing_for)}, for {_minutes(duration)}",
        steps=tuple(steps),
        # 停止抖动后再跑 45 分钟：静默期关闭事件、一个 flapping 窗口（30 分钟）后取消标记
        until=steps[-1].at + timedelta(minutes=45),
    )


def _minutes(delta: timedelta) -> str:
    return f"{delta.total_seconds() / 60:g} min"
