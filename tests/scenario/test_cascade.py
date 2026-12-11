"""场景：级联故障（根目录第 4 条，二级关联简化版）。

orders-db 出问题，checkout-api、gateway 跟着报警；用 generic 格式接入。
两个变体：根因先到（挂成一组），根因后到（不换根，只记疑似根因）。
"""

from datetime import datetime

from alert_triage.generators.cascade import ROOT, cascade


def by_service(harness):
    return {row["service"]: row for row in harness.incidents()}


def closed_at(row):
    return datetime.fromisoformat(row["resolved_at"])


def test_root_cause_first_groups_dependents_under_it(harness):
    scenario = cascade(root_first=True)
    midway = []
    harness.replayer.play(scenario, after_post=lambda step: midway.append(harness.health()["conservation"]))
    assert all(c["balanced"] for c in midway)

    incidents = by_service(harness)
    assert set(incidents) == {"orders-db", "checkout-api", "gateway"}  # gateway 的两个节点是同一个事件
    root = incidents[ROOT]
    assert root["parent_id"] is None
    assert root["severity"] == "P1"
    for service in ("checkout-api", "gateway"):
        child = incidents[service]
        assert child["parent_id"] == root["id"]  # 一层：gateway 也直接挂在根下，不挂在 checkout-api 下
        assert "linked_to_parent" in harness.timeline(child["id"])
    assert harness.timeline(root["id"]).count("child_linked") == 2

    # 通知：根因 page 一次；子事件只发 info 给各自的团队（根目录第 4 条）
    assert harness.pages() == [root["id"]]
    opened = {incident: (level, teams) for incident, kind, level, teams in harness.sent() if kind == "opened"}
    assert opened[incidents["checkout-api"]["id"]] == ("info", ("payments",))
    assert opened[incidents["gateway"]["id"]] == ("info", ("edge",))

    # 全部关闭；父事件等子事件都关了才关（根目录第 7 条）
    assert all(row["status"] == "resolved" for row in incidents.values())
    assert closed_at(root) >= max(closed_at(incidents[s]) for s in ("checkout-api", "gateway"))

    assert harness.health()["conservation"] == {
        "received": 8, "rejected": 0, "duplicate": 0, "suppressed": 0,
        "attached": 8, "pending": 0, "balanced": True,
    }


def test_root_cause_last_is_not_re_rooted(harness):
    harness.replayer.play(cascade(root_first=False))

    incidents = by_service(harness)
    assert set(incidents) == {"orders-db", "checkout-api", "gateway"}
    # 不做 re-root：更上游的事件后开出，不收编已有的事件，各自独立
    assert all(row["parent_id"] is None for row in incidents.values())
    # 先开的下游事件记"疑似更上游根因，待确认"，后开的 orders-db 注明它可能是根因
    assert "suspected_upstream_root" in harness.timeline(incidents["gateway"]["id"])
    assert "suspected_upstream_root" in harness.timeline(incidents["checkout-api"]["id"])
    assert "possible_root_of" in harness.timeline(incidents[ROOT]["id"])
    # 不换根的代价：三个独立事件各 page 一次；先开的两个各收到"疑似更上游根因"的 info
    assert len(harness.pages()) == 3
    suspected = [incident for incident, kind, _, _ in harness.sent() if kind == "suspected_upstream_root"]
    assert sorted(suspected) == sorted([incidents["gateway"]["id"]] * 2 + [incidents["checkout-api"]["id"]])

    assert all(row["status"] == "resolved" for row in incidents.values())
    conservation = harness.health()["conservation"]
    assert (conservation["attached"], conservation["pending"], conservation["balanced"]) == (8, 0, True)
