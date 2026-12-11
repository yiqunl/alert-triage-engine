"""场景：慢燃（根目录"慢燃的燃烧率告警正确归并、升级"，第 6 条）。

燃烧率在上游计算，本服务只收到算好的告警：先 6h 窗口的 ticket，40 分钟后 1h 窗口的 page，
再先后恢复。两个窗口是同一个 SLO 的同一个问题。
"""

from datetime import datetime, timedelta

from alert_triage.generators.replay import SETTLE_EVERY
from alert_triage.generators.slow_burn import SERVICE, slow_burn

QUIET = timedelta(minutes=5)  # rules/correlate.toml 的 quiet_minutes


def test_burn_windows_merge_into_one_incident_that_escalates(harness):
    scenario = slow_burn()
    midway = []
    harness.replayer.play(scenario, after_post=lambda step: midway.append(harness.health()["conservation"]))
    assert all(c["balanced"] for c in midway)

    [incident] = harness.incidents()
    assert (incident["service"], incident["alertname"]) == (SERVICE, "ErrorBudgetBurn")
    timeline = harness.timeline_at(incident["id"])
    kinds = [kind for _, kind in timeline]
    assert kinds.count("opened") == 1

    def first(kind):
        return next(at for at, k in timeline if k == kind)

    # ticket 先到：按 P3 开事件；page 到来时（第 2 步）升到 P1，只升不降
    page_fired = scenario.steps[1].at
    assert first("opened") == scenario.steps[0].at
    assert first("escalated") == page_fired
    assert incident["severity"] == "P1"

    # page 先恢复时事件不关（ticket 仍在 firing），两条都恢复后静默满 5 分钟关闭
    assert incident["status"] == "resolved"
    last_recovery = scenario.steps[-1].at
    assert QUIET <= first("resolved") - last_recovery < QUIET + SETTLE_EVERY

    # 通知：慢燃先开 ticket，快燃来了升级为 page，关闭时 info 收尾
    assert [(kind, level) for _, kind, level, _ in harness.sent()] == [
        ("opened", "ticket"), ("escalated", "page"), ("resolved", "info")]

    assert harness.health()["conservation"] == {
        "received": 4, "rejected": 0, "duplicate": 0, "suppressed": 0,
        "attached": 4, "pending": 0, "balanced": True,
    }


def test_burn_alert_is_linked_under_the_cascade_root_cause(harness):
    harness.replayer.play(slow_burn(with_root_cause=True))

    incidents = {row["service"]: row for row in harness.incidents()}
    assert set(incidents) == {"orders-db", SERVICE}
    root, symptom = incidents["orders-db"], incidents[SERVICE]
    # 燃烧率告警是用户可感知的症状，挂到根因下（根目录第 4、6 条）
    assert symptom["parent_id"] == root["id"]
    assert symptom["severity"] == "P1"
    # 根因先恢复，但要等症状的事件关闭后才关闭
    assert all(row["status"] == "resolved" for row in incidents.values())
    assert datetime.fromisoformat(root["resolved_at"]) >= datetime.fromisoformat(symptom["resolved_at"])
    # 通知：只有根因 page；症状事件开出时只发 info，之后的升级被抑制（父事件已经 page 过）
    assert harness.pages() == [root["id"]]
    assert harness.health()["notify"]["suppressed_by_reason"] == {"child_of_parent": 1}
    assert harness.health()["conservation"]["balanced"]
