"""选规则与算指纹的单元测试。"""

from datetime import datetime, timezone
from pathlib import Path

from alert_triage.fingerprint.compute import FingerprintResult, fingerprint, select_rule
from alert_triage.fingerprint.rules import load_rules, parse_rules
from alert_triage.ingest.model import Alert
from alert_triage.ingest.quality import label_hash

T0 = datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc)
DEFAULT_RULES = load_rules(Path(__file__).parents[2] / "rules" / "fingerprint.toml")


def make_alert(**labels):
    base = {"service": "checkout-api", "alertname": "HighLatency", "severity": "critical"}
    base.update(labels)
    base = {k: v for k, v in base.items() if v is not None}  # 传 None 表示去掉这个标签
    return Alert(
        status="firing",
        labels=base,
        annotations={},
        starts_at=T0,
        ends_at=None,
        source="prom",
        label_hash=label_hash(base),
        received_at=T0,
    )


def rules(*extra, global_exclude=("pod", "host", "instance")):
    default = {
        "id": "default",
        "version": 1,
        "priority": 0,
        "scope": {"global": True},
        "exclude_labels": list(global_exclude),
    }
    return parse_rules({"rules": [default, *extra]})


def rule(id, priority, scope, **labels):
    return {"id": id, "version": 1, "priority": priority, "scope": scope, **labels}


def fp(alert, ruleset=DEFAULT_RULES):
    return fingerprint(alert, ruleset).fingerprint


# ---------- 默认规则：去掉高基数标签 ----------

def test_alerts_from_different_pods_share_a_fingerprint():
    a = make_alert(pod="checkout-7f9-a", instance="10.0.0.1:9100")
    b = make_alert(pod="checkout-7f9-b", instance="10.0.0.2:9100")
    c = make_alert(pod="checkout-7f9-c", instance="10.0.0.3:9100")
    assert fp(a) == fp(b) == fp(c)
    # 判重身份仍然不同：三条都是真实存在的告警
    assert len({a.label_hash, b.label_hash, c.label_hash}) == 3


def test_alerts_from_different_hosts_share_a_fingerprint():
    assert fp(make_alert(host="db-replica-01")) == fp(make_alert(host="db-replica-02"))


def test_every_default_high_cardinality_label_is_ignored():
    noisy = make_alert(
        instance="i", pod="p", container="c", host="h", ip="10.0.0.9", request_id="r", trace_id="t"
    )
    assert fp(noisy) == fp(make_alert())


def test_low_cardinality_labels_still_split_fingerprints():
    assert fp(make_alert(region="us-east")) != fp(make_alert(region="us-west"))


def test_severity_does_not_split_fingerprints_by_default():
    """同一个告警的 warning / critical 两个级别是同一类问题（默认规则第 2 版）。"""
    assert fp(make_alert(severity="critical")) == fp(make_alert(severity="warning"))


def test_label_order_does_not_matter():
    a = make_alert(region="us-east", env="prod")
    reordered = Alert(**{**a.__dict__, "labels": dict(reversed(list(a.labels.items())))})
    assert fp(a) == fp(reordered)


def test_result_carries_rule_id_and_version():
    result = fingerprint(make_alert(), DEFAULT_RULES)
    assert result == FingerprintResult(fingerprint=result.fingerprint, rule_id="default", rule_version=3)
    assert len(result.fingerprint) == 64


def test_fingerprint_differs_from_label_hash_when_labels_are_dropped():
    alert = make_alert(pod="p1")
    assert fp(alert) != alert.label_hash


# ---------- service 和 alertname 永远参与 ----------

def test_different_services_never_share_a_fingerprint():
    ruleset = rules(global_exclude=("service", "alertname", "pod"))
    assert fp(make_alert(service="checkout-api"), ruleset) != fp(make_alert(service="payment-db"), ruleset)


def test_different_alertnames_never_share_a_fingerprint():
    ruleset = rules(rule("coarse", 10, {"service": "checkout-api"}, include_labels=[]))
    assert fp(make_alert(alertname="HighLatency"), ruleset) != fp(make_alert(alertname="ErrorRate"), ruleset)


def test_empty_include_groups_by_service_and_alertname_only():
    ruleset = rules(rule("coarse", 10, {"service": "checkout-api"}, include_labels=[]))
    a = make_alert(region="us-east", severity="critical")
    b = make_alert(region="us-west", severity="warning")
    assert fp(a, ruleset) == fp(b, ruleset)


# ---------- include / exclude ----------

def test_include_keeps_only_listed_labels():
    ruleset = rules(rule("by-region", 10, {"service": "checkout-api"}, include_labels=["region"]))
    a = make_alert(region="us-east", env="prod", severity="critical")
    b = make_alert(region="us-east", env="staging", severity="warning")
    c = make_alert(region="us-west")
    assert fp(a, ruleset) == fp(b, ruleset)
    assert fp(a, ruleset) != fp(c, ruleset)


def test_include_can_bring_back_a_label_the_default_drops():
    ruleset = rules(rule("by-host", 10, {"service": "payment-db"}, include_labels=["host"]))
    a = make_alert(service="payment-db", host="db-replica-01")
    b = make_alert(service="payment-db", host="db-replica-02")
    assert fp(a, ruleset) != fp(b, ruleset)


def test_included_label_missing_from_alert_is_treated_as_absent():
    ruleset = rules(rule("by-region", 10, {"service": "checkout-api"}, include_labels=["region"]))
    without = make_alert(region=None)
    empty = make_alert(region="")
    # 不报错；"没有这个标签"和"标签值为空字符串"是两种情况
    assert fp(without, ruleset) != fp(empty, ruleset)
    assert fingerprint(without, ruleset).rule_id == "by-region"


# ---------- 选规则 ----------

THREE_LEVELS = rules(
    rule("checkout-all", 10, {"service": "checkout-api"}, exclude_labels=["region"]),
    rule("checkout-latency", 20, {"service": "checkout-api", "alertname": "HighLatency"},
         include_labels=["region"]),
)


def test_service_and_alertname_rule_wins_when_it_has_highest_priority():
    assert select_rule(make_alert().labels, THREE_LEVELS).id == "checkout-latency"


def test_service_rule_applies_to_other_alertnames():
    assert select_rule(make_alert(alertname="ErrorRate").labels, THREE_LEVELS).id == "checkout-all"


def test_other_services_fall_back_to_global_rule():
    assert select_rule(make_alert(service="payment-db").labels, THREE_LEVELS).id == "default"


def test_priority_decides_even_against_more_specific_scope():
    # 统一按 priority：服务级规则 priority 更高时，胜过服务 + 告警名规则
    ruleset = rules(
        rule("checkout-all", 30, {"service": "checkout-api"}, exclude_labels=[]),
        rule("checkout-latency", 20, {"service": "checkout-api", "alertname": "HighLatency"},
             include_labels=[]),
    )
    assert select_rule(make_alert().labels, ruleset).id == "checkout-all"


def test_alertname_scope_does_not_match_another_service():
    ruleset = rules(rule("latency", 10, {"service": "checkout-api", "alertname": "HighLatency"},
                         include_labels=[]))
    assert select_rule(make_alert(service="payment-db").labels, ruleset).id == "default"


def test_same_alert_through_different_rules_can_differ():
    # 规则变更后，同一类告警可能算出新指纹（有意接受的代价，见 fingerprint/CLAUDE.md）
    alert = make_alert(region="us-east")
    before = rules()
    after = rules(rule("coarse", 10, {"service": "checkout-api"}, include_labels=[]))
    assert fp(alert, before) != fp(alert, after)


def test_version_bump_alone_keeps_fingerprint():
    alert = make_alert(region="us-east")
    v1 = rules(rule("r", 10, {"service": "checkout-api"}, include_labels=["region"]))
    v2 = rules({**rule("r", 10, {"service": "checkout-api"}, include_labels=["region"]), "version": 2})
    assert fp(alert, v1) == fp(alert, v2)
    assert fingerprint(alert, v2).rule_version == 2


def test_burn_rate_windows_of_one_slo_share_a_fingerprint():
    """上游的燃烧率告警按窗口分条（根目录第 6 条）：同一个 SLO 的不同窗口是同一个问题。"""
    slow = make_alert(alertname="ErrorBudgetBurn", slo="checkout-availability",
                      long="6h", short="30m", severity="ticket")
    fast = make_alert(alertname="ErrorBudgetBurn", slo="checkout-availability",
                      long="1h", short="5m", severity="page")
    other_slo = make_alert(alertname="ErrorBudgetBurn", slo="checkout-latency",
                           long="1h", short="5m", severity="page")
    assert fingerprint(slow, DEFAULT_RULES).fingerprint == fingerprint(fast, DEFAULT_RULES).fingerprint
    assert slow.label_hash != fast.label_hash  # 仍是两个成员，各自 firing / resolved
    assert fingerprint(other_slo, DEFAULT_RULES).fingerprint != fingerprint(fast, DEFAULT_RULES).fingerprint
