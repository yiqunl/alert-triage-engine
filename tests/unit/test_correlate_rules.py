"""关联规则：加载校验、按 scope 选规则、未写字段回退到全局规则、版本号保护。"""

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from alert_triage.correlate.rules import (
    CorrelateSettings,
    Flapping,
    RuleBook,
    load_rules,
    parse_rules,
    rule_content,
    settings_for,
)
from alert_triage.rulebase import RuleError
from alert_triage.storage.rules import RuleHistoryRepository
from alert_triage.storage.sqlite import connect

DEFAULT_RULES = Path(__file__).parents[2] / "rules" / "correlate.toml"
T0 = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)
CHECKOUT = {"service": "checkout-api", "alertname": "HighLatency"}
# 全局规则的 flapping 默认值（与 rules/correlate.toml 相同）
FLAP = Flapping(window=timedelta(minutes=30), threshold=3, expire=timedelta(minutes=60))


def global_rule(**overrides):
    rule = {"id": "default", "version": 1, "priority": 0, "scope": {"global": True},
            "reopen_window_minutes": 30, "quiet_minutes": 5,
            "min_members": 0, "hold_minutes": 30, "escalate": [],
            "flap_window_minutes": 30, "flap_threshold": 3, "flap_expire_minutes": 60}
    rule.update(overrides)
    return rule


def service_rule(**overrides):
    rule = {"id": "checkout", "version": 1, "priority": 10, "scope": {"service": "checkout-api"}}
    rule.update(overrides)
    return rule


def parse(*rules):
    return parse_rules({"rules": list(rules)})


# ---------- 默认规则文件 ----------

def test_default_rules_file_is_valid():
    rules = load_rules(DEFAULT_RULES)
    assert settings_for(CHECKOUT, rules) == CorrelateSettings("default", 4, timedelta(minutes=30), timedelta(minutes=5), None, FLAP
)


# ---------- 选规则与回退 ----------

def test_service_rule_overrides_the_global_value():
    rules = parse(global_rule(), service_rule(reopen_window_minutes=120))
    assert settings_for(CHECKOUT, rules) == CorrelateSettings("checkout", 1, timedelta(minutes=120), timedelta(minutes=5), None, FLAP
)


def test_other_services_use_the_global_rule():
    rules = parse(global_rule(), service_rule(reopen_window_minutes=120))
    other = {"service": "payment-db", "alertname": "HighLatency"}
    assert settings_for(other, rules) == CorrelateSettings("default", 1, timedelta(minutes=30), timedelta(minutes=5), None, FLAP
)


def test_unset_field_falls_back_to_the_global_rule_but_rule_id_is_the_service_rule():
    rules = parse(global_rule(), service_rule())  # 服务规则什么参数都没写
    assert settings_for(CHECKOUT, rules) == CorrelateSettings("checkout", 1, timedelta(minutes=30), timedelta(minutes=5), None, FLAP
)


def test_fallback_skips_intermediate_service_rules():
    """只回退到全局规则，不从优先级更低的服务规则继承。"""
    rules = parse(
        global_rule(),
        service_rule(reopen_window_minutes=120),
        service_rule(id="checkout-latency", priority=20,
                     scope={"service": "checkout-api", "alertname": "HighLatency"}),
    )
    settings = settings_for(CHECKOUT, rules)
    assert (settings.rule_id, settings.reopen_window) == ("checkout-latency", timedelta(minutes=30))


# ---------- 校验 ----------

@pytest.mark.parametrize(("rules", "message"), [
    ([global_rule(reopen_window_minutes=None)], "must be an integer"),
    ([{k: v for k, v in global_rule().items() if k != "reopen_window_minutes"}], "must set every setting"),
    ([global_rule(reopen_window_minutes=0)], ">= 1"),
    ([global_rule(reopen_window_minutes="30")], "must be an integer"),
    ([global_rule(reopen_window_minutes=True)], "must be an integer"),
    ([global_rule(quiet=5)], "unknown keys"),
    ([global_rule(), service_rule(reopen_window_minutes=-5)], ">= 1"),
    ([service_rule(reopen_window_minutes=10)], "exactly one global rule"),
    ([global_rule(), service_rule(priority=0)], "must be higher than the global rule"),
])
def test_invalid_rules_are_rejected(rules, message):
    with pytest.raises(RuleError, match=message):
        parse(*rules)


# ---------- 版本号保护（与指纹规则分开记） ----------

def test_rule_content_ignores_id_and_version():
    a, = parse(global_rule())
    b, = parse(global_rule(id="renamed", version=7))
    assert rule_content(a) == rule_content(b)


def test_changing_reopen_window_without_bumping_version_is_rejected(tmp_path):
    conn = connect(":memory:")
    history = RuleHistoryRepository(conn)
    path = tmp_path / "correlate.toml"
    text = DEFAULT_RULES.read_text(encoding="utf-8")
    path.write_text(text, encoding="utf-8")
    book = RuleBook(path, history, T0)

    path.write_text(text.replace("reopen_window_minutes = 30", "reopen_window_minutes = 60"), encoding="utf-8")
    with pytest.raises(RuleError, match="bump the version"):
        book.reload(history, T0)
    assert settings_for(CHECKOUT, book.rules).reopen_window == timedelta(minutes=30)
    assert set(history.known("correlate")) == {("default", 4)}
    assert history.known("fingerprint") == {}  # 两类规则各记各的，同名 id 互不影响
    conn.close()


# ---------- quiet_minutes（8c） ----------

def test_service_rule_can_override_quiet_minutes_only():
    rules = parse(global_rule(), service_rule(quiet_minutes=15))
    assert settings_for(CHECKOUT, rules) == CorrelateSettings(
        "checkout", 1, timedelta(minutes=30), timedelta(minutes=15), None, FLAP
    )


@pytest.mark.parametrize("value", [0, -1, "5", 1.5])
def test_invalid_quiet_minutes_is_rejected(value):
    with pytest.raises(RuleError, match="quiet_minutes"):
        parse(global_rule(quiet_minutes=value))


def test_global_rule_without_quiet_minutes_is_rejected():
    rule = global_rule()
    del rule["quiet_minutes"]
    with pytest.raises(RuleError, match=r"missing \['quiet_minutes'\]"):
        parse(rule)


def test_unset_settings_are_not_part_of_the_content():
    """以后新增参数时，没用到它的已有规则内容不变，不会被误判成"改了内容没升版本"。"""
    team, _ = parse(global_rule(), service_rule())  # 按 priority 从高到低；服务规则没写任何参数
    assert "reopen_window_minutes" not in rule_content(team)
    assert "null" not in rule_content(team).replace('"alertname": null', "")


def test_adding_quiet_minutes_did_not_change_existing_rule_content():
    """只写了重开窗口的服务规则，在新增 quiet_minutes 参数之后内容不变。"""
    team, _ = parse(global_rule(), service_rule(reopen_window_minutes=120))  # 按 priority 从高到低
    assert "quiet_minutes" not in rule_content(team)
    assert '"reopen_window_minutes": 120' in rule_content(team)


# ---------- 8b 聚合参数 ----------

def test_aggregation_is_off_by_default():
    assert settings_for(CHECKOUT, parse(global_rule())).aggregation is None


def test_service_rule_turns_on_aggregation_and_falls_back_for_the_rest():
    rules = parse(global_rule(), service_rule(min_members=10, escalate=[[10, "P2"], [30, "P1"]]))
    aggregation = settings_for(CHECKOUT, rules).aggregation
    assert aggregation.min_members == 10
    assert aggregation.hold == timedelta(minutes=30)  # 取自全局规则
    assert aggregation.escalate == ((10, "P2"), (30, "P1"))


@pytest.mark.parametrize(("members", "expected"), [(9, None), (10, "P2"), (29, "P2"), (30, "P1"), (500, "P1")])
def test_escalate_ladder(members, expected):
    rules = parse(global_rule(), service_rule(min_members=10, escalate=[[10, "P2"], [30, "P1"]]))
    assert settings_for(CHECKOUT, rules).aggregation.severity_for(members) == expected


@pytest.mark.parametrize(("overrides", "message"), [
    ({"min_members": 1}, "min_members"),
    ({"min_members": -1}, "min_members"),
    ({"min_members": 10, "escalate": [10, "P2"]}, "escalate"),
    ({"min_members": 10, "escalate": [[10, "p2"]]}, "escalate"),
    ({"min_members": 10, "escalate": [[10, "P2", 1]]}, "escalate"),
    ({"min_members": 10, "escalate": [[True, "P2"]]}, "escalate"),
    ({"min_members": 10, "escalate": "P1"}, "escalate"),
    ({"min_members": 10, "escalate": [[30, "P1"], [10, "P2"]]}, "go up"),
    ({"min_members": 10, "escalate": [[10, "P1"], [30, "P2"]]}, "go up"),
    ({"min_members": 10, "escalate": [[5, "P2"]]}, ">= 'min_members'"),
    ({"escalate": [[10, "P2"]]}, "needs aggregation"),  # 全局 min_members = 0
    ({"hold_minutes": 0}, "hold_minutes"),
])
def test_invalid_aggregation_settings_are_rejected(overrides, message):
    with pytest.raises(RuleError, match=message):
        parse(global_rule(), service_rule(**overrides))


def test_aggregation_example_in_toml_parses(tmp_path):
    """TOML 的阶梯是混合类型数组（[成员数, 级别]），用真实文件验证能解析。"""
    path = tmp_path / "correlate.toml"
    text = DEFAULT_RULES.read_text(encoding="utf-8")
    example = text[text.index("# [[rules]]\n# id = \"node-cpu-aggregate\""):]
    path.write_text(text + "\n" + example.replace("# ", "").replace("#\n", "\n"), encoding="utf-8")
    rules = load_rules(path)
    node_cpu = settings_for({"service": "node", "alertname": "HighCPU"}, rules)
    assert node_cpu.rule_id == "node-cpu-aggregate"
    assert node_cpu.aggregation.escalate == ((10, "P2"), (30, "P1"))


# ---------- 8d flapping 参数 ----------

def test_flapping_settings_come_from_the_global_rule_by_default():
    assert settings_for(CHECKOUT, parse(global_rule())).flapping == FLAP


def test_service_rule_can_turn_flapping_off():
    rules = parse(global_rule(), service_rule(flap_threshold=0))
    assert settings_for(CHECKOUT, rules).flapping is None


@pytest.mark.parametrize(("overrides", "message"), [
    ({"flap_threshold": 1}, "flap_threshold"),
    ({"flap_threshold": -2}, "flap_threshold"),
    ({"flap_window_minutes": 0}, "flap_window_minutes"),
    ({"flap_expire_minutes": "60"}, "flap_expire_minutes"),
])
def test_invalid_flapping_settings_are_rejected(overrides, message):
    with pytest.raises(RuleError, match=message):
        parse(global_rule(), service_rule(**overrides))
