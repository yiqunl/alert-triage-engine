"""场景：全链路风暴，反序到达（最复杂的场景）。

orders-db 数据集群最先出问题、告警最后才到；在它之前 gateway 40 个节点、checkout-api 300 个 pod
各自刮起风暴，checkout 的 SLO 燃烧率也报了 page，另有一个不相关的批处理碰巧出问题。
同时考：风暴降噪（指纹、幂等、背压）、级联关联、不换根（根目录第 4 条）、燃烧率归并（第 6 条）、守恒（第 16 条）。
"""

from dataclasses import replace
from datetime import timedelta

from alert_triage.generators.cascade_storm import DB_NODES, cascade_storm


def expected_counts(scenario):
    """按幂等键（来源、全部 labels、开始时间、状态）独立算出预期的接收数和重复投递数。"""
    keys = [(s.source, tuple(sorted(a.labels.items())), a.starts, a.status)
            for s in scenario.steps for a in s.alerts]
    return len(keys), len(keys) - len(set(keys))


def by_alert(harness):
    return {(row["service"], row["alertname"]): row for row in harness.incidents()}


def test_full_chain_storm_reaches_five_incidents_without_re_rooting(harness):
    scenario = cascade_storm()
    received, duplicates = expected_counts(scenario)
    assert duplicates > 0  # 这个种子确实有重发

    midway = []

    def check_midway(step):
        health = harness.health()
        midway.append(health["conservation"])
        # 背压：几百条告警，同时在队列里的指纹也只有那几个
        assert health["correlate"]["queue_depth"] <= 5

    harness.replayer.play(scenario, after_post=check_midway)
    assert all(c["balanced"] for c in midway)
    assert any(c["pending"] > 0 for c in midway)

    # 几百条告警只开 5 个事件：每一层一个，燃烧率一个，干扰项一个
    incidents = by_alert(harness)
    assert set(incidents) == {("gateway", "UpstreamTimeouts"), ("checkout-api", "HighErrorRate"),
                              ("checkout-api", "ErrorBudgetBurn"), ("inventory-sync", "JobFailed"),
                              ("orders-db", "ReplicationLagHigh")}
    gateway = incidents[("gateway", "UpstreamTimeouts")]
    checkout = incidents[("checkout-api", "HighErrorRate")]
    burn = incidents[("checkout-api", "ErrorBudgetBurn")]
    batch = incidents[("inventory-sync", "JobFailed")]
    db = incidents[("orders-db", "ReplicationLagHigh")]
    assert all(row["status"] == "resolved" for row in incidents.values())
    assert all(row["parent_id"] is None for row in incidents.values())  # 不换根：没有任何事件被移动

    # 事件 = 各层的成员数：40 个 gateway 节点、300 个 pod、3 个数据库节点
    members = harness.client.get(f"/incidents/{gateway['id']}").json()["members"]
    assert len(members) == 40
    assert len(harness.client.get(f"/incidents/{checkout['id']}").json()["members"]) == 300
    assert len(harness.client.get(f"/incidents/{db['id']}").json()["members"]) == len(DB_NODES)

    # 根因最后到：orders-db 开出时，已开的三个事件都记"疑似更上游根因"，它自己记可能是谁的根因
    assert max(row["id"] for row in incidents.values()) == db["id"]
    for row in (gateway, checkout, burn):
        assert "suspected_upstream_root" in harness.timeline(row["id"])
    assert "possible_root_of" in harness.timeline(db["id"])
    # 局限：燃烧率告警（症状）带 service=checkout-api，也被提示为 gateway 的疑似根因
    suspected = [i for i, kind, _, _ in harness.sent() if kind == "suspected_upstream_root"]
    assert sorted(suspected) == sorted([gateway["id"]] * 3 + [checkout["id"], burn["id"]])

    # 干扰项不在依赖图里：既不被提示、也不提示别人
    assert "suspected_upstream_root" not in harness.timeline(batch["id"])
    assert "possible_root_of" not in harness.timeline(batch["id"])
    assert batch["id"] not in suspected

    # 通知：不换根的代价，链上四个事件各 page 一次；干扰项走 ticket 给兜底团队
    assert sorted(harness.pages()) == sorted([gateway["id"], checkout["id"], burn["id"], db["id"]])
    opened = {i: (level, teams) for i, kind, level, teams in harness.sent() if kind == "opened"}
    assert opened[batch["id"]] == ("ticket", ("sre",))
    assert opened[gateway["id"]] == ("page", ("edge",))

    # RCA：根因告警到得最晚，但它的 startsAt 最早（0:00），草稿里写出来
    rca = harness.client.get(f"/incidents/{db['id']}/rca").text
    assert "Earliest alert startsAt: " in rca

    # 守恒：一条不少，时钟推进过所有窗口后待定为 0
    assert harness.health()["conservation"] == {
        "received": received, "rejected": 0, "duplicate": duplicates, "suppressed": 0,
        "attached": received - duplicates, "pending": 0, "balanced": True,
    }


def test_people_can_link_the_group_after_the_fact(harness):
    """演示里的那一幕：人确认根因，把三个事件挂到 orders-db 下。"""
    full = cascade_storm()
    # 只回放到 orders-db 开出之后、恢复之前：事件都还开着
    harness.replayer.play(replace(full, steps=tuple(s for s in full.steps if s.at <= timedelta(minutes=4)),
                                  until=timedelta(minutes=4)))
    incidents = by_alert(harness)
    db = incidents[("orders-db", "ReplicationLagHigh")]
    for key in (("gateway", "UpstreamTimeouts"), ("checkout-api", "HighErrorRate"), ("checkout-api", "ErrorBudgetBurn")):
        response = harness.client.post(f"/incidents/{incidents[key]['id']}/link",
                                       json={"actor": "colin", "parent_id": db["id"]})
        assert response.status_code == 200
    assert len(harness.client.get(f"/incidents/{db['id']}").json()["children"]) == 3


def test_deterministic():
    assert cascade_storm() == cascade_storm()
    assert cascade_storm(seed=1) != cascade_storm(seed=2)
