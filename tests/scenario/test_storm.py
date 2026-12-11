"""场景：告警风暴（根目录"风暴只产出 1 个事件"）。

500 个 pod 同时报同一个告警，部分 webhook 被重发，20 分钟后全部恢复。
走完整链路：HTTP 接入 -> 幂等 -> 指纹 -> 关联 -> 事件，假时钟推进过所有窗口。
"""

from datetime import datetime, timedelta

from alert_triage.generators.replay import SETTLE_EVERY
from alert_triage.generators.storm import SERVICE, storm

QUIET = timedelta(minutes=5)  # rules/correlate.toml 的 quiet_minutes


def expected_counts(scenario):
    """按幂等键（来源、全部 labels、开始时间、状态）独立算出预期的接收数和重复投递数。"""
    keys = [(s.source, tuple(sorted(a.labels.items())), a.starts, a.status)
            for s in scenario.steps for a in s.alerts]
    return len(keys), len(keys) - len(set(keys))


def test_storm_produces_one_incident_and_loses_nothing(harness):
    scenario = storm(pods=500, batch_size=100, redeliver=0.3, seed=7)
    received, duplicates = expected_counts(scenario)
    assert duplicates > 0  # 这个种子确实有重发，测的不是空集

    midway = []

    def check_midway(step):
        health = harness.health()
        midway.append(health["conservation"])
        # 背压：风暴再大，队列里也只有这 1 个指纹
        assert health["correlate"]["queue_depth"] <= 1

    harness.replayer.play(scenario, after_post=check_midway)

    # 中途：每个请求落库后（关联之前）守恒都成立，而且确实有告警处于"待定"
    assert all(c["balanced"] for c in midway)
    assert any(c["pending"] > 0 for c in midway)

    # 结束：只有 1 个事件，已经恢复并关闭
    [incident] = harness.incidents()
    assert (incident["service"], incident["severity"], incident["status"]) == (SERVICE, "P1", "resolved")
    assert incident["parent_id"] is None
    assert harness.timeline(incident["id"]).count("opened") == 1
    # 最后一个 pod 恢复后静默满 5 分钟才关闭（精度是回放的推进步长）
    quiet = datetime.fromisoformat(incident["resolved_at"]) - datetime.fromisoformat(incident["recovered_at"])
    assert QUIET <= quiet < QUIET + SETTLE_EVERY

    # 通知：500 个 pod 的风暴只 page 一次，恢复后发一条 info 收尾
    assert harness.sent() == [(incident["id"], "opened", "page", ("payments",)),
                              (incident["id"], "resolved", "info", ("payments",))]

    # 守恒：一条不少，时钟推进过所有窗口后待定为 0
    assert harness.health()["conservation"] == {
        "received": received, "rejected": 0, "duplicate": duplicates, "suppressed": 0,
        "attached": received - duplicates, "pending": 0, "balanced": True,
    }
