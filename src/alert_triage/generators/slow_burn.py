"""慢燃：上游（Prometheus）算出的 SLO 燃烧率告警，先慢后快（根目录第 6 条）。

本服务不接收指标（根目录"边界"），燃烧率在上游按多窗口规则计算，
送进来的是算好的告警（约定见 docs/slo-burn-rate.md，参考 Pyrra 的写法）：
alertname = ErrorBudgetBurn，labels 带 service、slo、long / short（窗口）、severity = page / ticket。

时间线：
- 0 分钟：6h 慢燃窗口超过阈值 -> ticket firing；
- 40 分钟：燃烧加速，1h 快燃窗口也超过阈值 -> page firing；
- 70 分钟：快燃的短窗口先恢复 -> page resolved；
- 100 分钟：慢燃也恢复 -> ticket resolved。
预期：同一个事件，先按 ticket 开 P3，page 到来时升到 P1，两条都恢复后静默期满关闭。

with_root_cause=True 时，orders-db 先出问题（2 分钟前），checkout-api 的燃烧率告警是
用户可感知的症状，按依赖图挂到 orders-db 的事件下。
"""

from datetime import timedelta

from alert_triage.generators.scenario import Scenario, Step, SyntheticAlert

SOURCE = "prom-slo"
SERVICE = "checkout-api"
SLO = "checkout-availability"
SEND_DELAY = timedelta(seconds=30)  # 规则评估 + Alertmanager group_wait


def _burn(long: str, short: str, severity: str) -> dict[str, str]:
    return {"alertname": "ErrorBudgetBurn", "service": SERVICE, "slo": SLO,
            "long": long, "short": short, "severity": severity}


def _minutes(n: float) -> timedelta:
    return timedelta(minutes=n)


def slow_burn(with_root_cause: bool = False) -> Scenario:
    # 有根因时 orders-db 先出问题，燃烧率告警整体晚 2 分钟（场景时间从 0 开始）
    t0 = _minutes(2) if with_root_cause else _minutes(0)
    ticket = _burn("6h", "30m", "ticket")
    page = _burn("1h", "5m", "page")
    # (告警, 故障开始, 结束或 None, 说明)；每条在状态变化后 SEND_DELAY 发出
    changes = [
        (ticket, t0, None, "error budget burning 6x over 6h"),
        (page, t0 + _minutes(40), None, "error budget burning 14.4x over 1h"),
        (page, t0 + _minutes(40), t0 + _minutes(70), ""),
        (ticket, t0, t0 + _minutes(100), ""),
    ]
    steps = [_step(SOURCE, labels, starts, ends, summary) for labels, starts, ends, summary in changes]
    if with_root_cause:
        db = {"alertname": "ReplicationLagHigh", "service": "orders-db", "severity": "critical",
              "instance": "orders-db-0:9187"}
        steps += [_step("prom-db", db, _minutes(0), None, "replica lag above 30s"),
                  _step("prom-db", db, _minutes(0), _minutes(95), "")]
    steps.sort(key=lambda step: step.at)
    return Scenario(
        name="slow-burn-cascade" if with_root_cause else "slow-burn",
        description=f"{SLO} burns slowly (ticket), then fast (page), then recovers"
                    + ("; orders-db fails first" if with_root_cause else ""),
        steps=tuple(steps),
        until=steps[-1].at + _minutes(15),
    )


def _step(source: str, labels: dict[str, str], starts: timedelta, ends: timedelta | None, summary: str) -> Step:
    alert = SyntheticAlert("resolved" if ends else "firing", labels, starts, ends, summary)
    return Step((ends or starts) + SEND_DELAY, "alertmanager", source, (alert,))
