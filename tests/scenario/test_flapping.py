"""场景：抖动（根目录"flapping 被抑制"）。

orders-db 的一条磁盘延迟告警每 5 分钟 firing 一次、1 分钟后恢复，持续 90 分钟。
每一轮都是新的故障，接入不去重；降噪靠 8c（恢复不满静默期不关闭）和 8d（标记 flapping）。
"""

from datetime import timedelta

from alert_triage.generators.flapping import SERVICE, flapping
from alert_triage.generators.replay import SETTLE_EVERY

# rules/correlate.toml 的默认值
QUIET = timedelta(minutes=5)
FLAP_WINDOW = timedelta(minutes=30)
FLAP_EXPIRE = timedelta(minutes=60)


def firing_steps(scenario):
    return [s for s in scenario.steps if s.alerts[0].status == "firing"]


def test_flapping_alert_stays_one_incident_marked_and_reminded_once(harness):
    scenario = flapping()
    firings = firing_steps(scenario)
    assert len(firings) == 18

    midway = []
    harness.replayer.play(scenario, after_post=lambda step: midway.append(harness.health()["conservation"]))
    assert all(c["balanced"] for c in midway)

    # 18 轮抖动始终是同一个事件：恢复后不到静默期又 firing，事件不关闭也不重开
    [incident] = harness.incidents()
    assert incident["service"] == SERVICE
    timeline = harness.timeline_at(incident["id"])
    kinds = [kind for _, kind in timeline]
    assert kinds.count("opened") == 1
    assert "reopened" not in kinds
    assert kinds.count("recovery_cleared") == len(firings) - 1  # 每次复发记一次 flap

    def first(kind):
        return next(at for at, k in timeline if k == kind)

    # 第 3 次 firing（30 分钟窗口内）标记 flapping，只标记一次
    assert kinds.count("flapping_marked") == 1
    marked = first("flapping_marked")
    assert firings[2].at <= marked < firings[3].at

    # 标记满 60 分钟仍在抖：提醒一次，只一次（抑制保险）
    assert kinds.count("flapping_persisting") == 1
    assert FLAP_EXPIRE <= first("flapping_persisting") - marked < FLAP_EXPIRE + SETTLE_EVERY

    # 停止抖动后：最后一次恢复静默满 5 分钟关闭事件。
    # 取消标记要等窗口内最多只剩 1 次 firing，即倒数第 2 次 firing 移出窗口时（8d 的滞后）
    last_resolved = scenario.steps[-1].at
    assert incident["status"] == "resolved"
    assert QUIET <= first("resolved") - last_resolved < QUIET + SETTLE_EVERY
    assert kinds.count("flapping_cleared") == 1
    assert FLAP_WINDOW <= first("flapping_cleared") - firings[-2].at < FLAP_WINDOW + SETTLE_EVERY
    assert incident["flapping"] == 0

    # 通知：开事件一次（P3 -> ticket）、标记 flapping 一次、持续抖动提醒一次、关闭收尾一次；
    # 其余 17 次静默期内的复发全部抑制，计数可见
    assert [(kind, level) for _, kind, level, _ in harness.sent()] == [
        ("opened", "ticket"), ("flapping_marked", "info"), ("flapping_persisting", "ticket"),
        ("resolved", "info")]
    assert harness.health()["notify"]["suppressed_by_reason"] == {"flap_in_quiet_period": len(firings) - 1}

    # 守恒：每一轮的 firing 和 resolved 都归入了事件，没有重复、没有待定
    assert harness.health()["conservation"] == {
        "received": 36, "rejected": 0, "duplicate": 0, "suppressed": 0,
        "attached": 36, "pending": 0, "balanced": True,
    }
