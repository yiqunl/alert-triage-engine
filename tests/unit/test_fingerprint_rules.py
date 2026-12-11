"""指纹规则文件加载与校验的单元测试。"""

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from alert_triage.fingerprint.rules import (
    FingerprintRule,
    RuleBook,
    RuleError,
    Scope,
    load_rules,
    parse_rules,
)
from alert_triage.storage.rules import RuleHistoryRepository
from alert_triage.storage.sqlite import connect

T0 = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)

DEFAULT_RULES = Path(__file__).parents[2] / "rules" / "fingerprint.toml"


def global_rule(**overrides):
    rule = {
        "id": "default",
        "version": 1,
        "priority": 0,
        "scope": {"global": True},
        "exclude_labels": ["pod"],
    }
    rule.update(overrides)
    return rule


def service_rule(**overrides):
    rule = {
        "id": "checkout",
        "version": 1,
        "priority": 10,
        "scope": {"service": "checkout-api"},
        "include_labels": ["region"],
    }
    rule.update(overrides)
    return rule


def parse(*rules):
    return parse_rules({"rules": list(rules)})


# ---------- 默认规则文件 ----------

def test_default_rules_file_is_valid():
    [rule] = load_rules(DEFAULT_RULES)
    assert rule.scope.is_global
    assert rule.version == 3
    assert rule.exclude_labels == {
        "instance", "pod", "container", "host", "ip", "request_id", "trace_id", "severity", "long", "short"
    }
    assert rule.include_labels is None


# ---------- 合法规则 ----------

def test_rules_are_parsed_into_model():
    rules = parse(global_rule(), service_rule())
    assert rules[0] == FingerprintRule(
        id="checkout",
        version=1,
        priority=10,
        scope=Scope(service="checkout-api"),
        include_labels=frozenset({"region"}),
    )
    assert rules[1].exclude_labels == frozenset({"pod"})


def test_rules_are_sorted_by_priority_descending():
    rules = parse(
        global_rule(),
        service_rule(id="a", priority=5),
        service_rule(id="b", priority=20, scope={"service": "checkout-api", "alertname": "X"}),
        service_rule(id="c", priority=7, scope={"service": "payment-db"}),
    )
    assert [r.id for r in rules] == ["b", "c", "a", "default"]


def test_service_with_alertname_scope():
    scope = {"service": "checkout-api", "alertname": "HighLatency"}
    [rule, _] = parse(global_rule(), service_rule(scope=scope))
    assert rule.scope == Scope(service="checkout-api", alertname="HighLatency")
    assert not rule.scope.is_global


def test_multiple_rules_for_one_service_with_different_priorities():
    rules = parse(
        global_rule(),
        service_rule(id="all", priority=10),
        service_rule(id="latency", priority=20, scope={"service": "checkout-api", "alertname": "X"}),
    )
    assert len(rules) == 3


def test_same_priority_in_different_services_is_allowed():
    rules = parse(
        global_rule(),
        service_rule(id="a", scope={"service": "checkout-api"}),
        service_rule(id="b", scope={"service": "payment-db"}),
    )
    assert len(rules) == 3


def test_empty_include_list_is_allowed():
    # 只按 service + alertname 聚合，最粗的粒度
    [rule, _] = parse(global_rule(), service_rule(include_labels=[]))
    assert rule.include_labels == frozenset()


def test_negative_global_priority_is_allowed():
    rules = parse(global_rule(priority=-5), service_rule(priority=0))
    assert [r.id for r in rules] == ["checkout", "default"]


# ---------- 单条规则不合法 ----------

@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"id": ""}, "'id'"),
        ({"id": 7}, "'id'"),
        ({"version": 0}, "'version'"),
        ({"version": "1"}, "'version'"),
        ({"version": True}, "'version'"),
        ({"priority": 1.5}, "'priority'"),
        ({"owner": "team-a"}, "unknown keys"),
        ({"include_labels": ["pod"]}, "exactly one of"),  # 同时有 include 和 exclude
        ({"exclude_labels": "pod"}, "list of non-empty strings"),
        ({"exclude_labels": ["pod", ""]}, "list of non-empty strings"),
        ({"exclude_labels": ["pod", "pod"]}, "duplicates"),
        ({"scope": {"global": False}}, "'scope'"),
        ({"scope": "global"}, "'scope'"),
    ],
)
def test_invalid_global_rule_is_rejected(overrides, message):
    with pytest.raises(RuleError, match=message):
        parse(global_rule(**overrides))


@pytest.mark.parametrize(
    "scope",
    [
        {"alertname": "HighLatency"},  # 只有告警名，没有服务
        {"service": ""},
        {"service": "checkout-api", "alertname": ""},
        {"service": "checkout-api", "region": "us-east"},  # 不支持的维度
        {"service": "checkout-api", "global": True},
        None,
    ],
)
def test_invalid_scope_is_rejected(scope):
    with pytest.raises(RuleError, match="'scope'"):
        parse(global_rule(), service_rule(scope=scope))


def test_rule_without_include_or_exclude_is_rejected():
    rule = service_rule()
    del rule["include_labels"]
    with pytest.raises(RuleError, match="exactly one of"):
        parse(global_rule(), rule)


def test_error_message_names_the_rule():
    with pytest.raises(RuleError, match=r"rule 'checkout' \(rules\[1\]\)"):
        parse(global_rule(), service_rule(version=0))


# ---------- 规则之间不合法 ----------

def test_duplicate_ids_are_rejected():
    with pytest.raises(RuleError, match="duplicate rule ids"):
        parse(global_rule(), service_rule(id="x"), service_rule(id="x", scope={"service": "b"}))


@pytest.mark.parametrize("count", [0, 2])
def test_exactly_one_global_rule_is_required(count):
    rules = [global_rule(id=f"g{i}", priority=-i) for i in range(count)]
    with pytest.raises(RuleError, match="exactly one global rule"):
        parse(*rules, service_rule())


def test_empty_rules_list_is_rejected():
    with pytest.raises(RuleError, match="exactly one global rule"):
        parse()


@pytest.mark.parametrize("priority", [0, -1])
def test_service_rule_must_outrank_global_rule(priority):
    with pytest.raises(RuleError, match="must be higher than the global rule"):
        parse(global_rule(priority=0), service_rule(priority=priority))


def test_same_scope_twice_is_rejected():
    with pytest.raises(RuleError, match="same scope"):
        parse(global_rule(), service_rule(id="a", priority=10), service_rule(id="b", priority=20))


def test_same_priority_within_one_service_is_rejected():
    # 服务规则和服务 + 告警名规则会同时匹配同一条告警，priority 相同就无法选择
    with pytest.raises(RuleError, match="share priority 10 within service 'checkout-api'"):
        parse(
            global_rule(),
            service_rule(id="all", priority=10),
            service_rule(id="latency", priority=10, scope={"service": "checkout-api", "alertname": "X"}),
        )


@pytest.mark.parametrize("data", [None, [], {"rules": {}}, {"rules": [], "extra": 1}, {}])
def test_bad_top_level_structure_is_rejected(data):
    with pytest.raises(RuleError, match=r"\[\[rules\]\]"):
        parse_rules(data)


@pytest.mark.parametrize("raw", ["not-a-table", 42])
def test_non_table_rule_is_rejected(raw):
    with pytest.raises(RuleError, match="must be a table"):
        parse(global_rule(), raw)


# ---------- 读文件 ----------

def test_load_rules_from_file(tmp_path):
    path = tmp_path / "rules.toml"
    path.write_text(
        '[[rules]]\nid = "default"\nversion = 1\npriority = 0\n'
        'scope = { global = true }\nexclude_labels = ["pod"]\n',
        encoding="utf-8",
    )
    [rule] = load_rules(path)
    assert rule.id == "default"


def test_missing_file_raises_rule_error(tmp_path):
    with pytest.raises(RuleError, match="cannot read rules file"):
        load_rules(tmp_path / "missing.toml")


def test_invalid_toml_raises_rule_error(tmp_path):
    path = tmp_path / "rules.toml"
    path.write_text("[[rules]\nid = ", encoding="utf-8")
    with pytest.raises(RuleError, match="invalid TOML"):
        load_rules(path)


# ---------- 重新加载 ----------

@pytest.fixture
def history():
    conn = connect(":memory:")
    yield RuleHistoryRepository(conn)
    conn.close()


VALID = (
    '[[rules]]\nid = "default"\nversion = {version}\npriority = 0\n'
    'scope = {{ global = true }}\nexclude_labels = ["pod"]\n'
)


def test_rulebook_loads_on_creation(tmp_path, history):
    path = tmp_path / "rules.toml"
    path.write_text(VALID.format(version=1), encoding="utf-8")
    assert RuleBook(path, history, T0).rules[0].version == 1


def test_rulebook_creation_fails_on_invalid_file(tmp_path, history):
    path = tmp_path / "rules.toml"
    path.write_text("not toml [", encoding="utf-8")
    with pytest.raises(RuleError):
        RuleBook(path, history, T0)


def test_reload_picks_up_changes(tmp_path, history):
    path = tmp_path / "rules.toml"
    path.write_text(VALID.format(version=1), encoding="utf-8")
    book = RuleBook(path, history, T0)
    path.write_text(VALID.format(version=2), encoding="utf-8")
    book.reload(history, T0)
    assert book.rules[0].version == 2


@pytest.mark.parametrize(
    "broken",
    [
        "not toml [",
        VALID.format(version=0),  # 校验失败
        VALID.format(version=2).replace("global = true", "service = \"x\""),  # 没有全局规则
    ],
)
def test_failed_reload_keeps_old_rules(tmp_path, history, broken):
    path = tmp_path / "rules.toml"
    path.write_text(VALID.format(version=1), encoding="utf-8")
    book = RuleBook(path, history, T0)
    before = book.rules
    path.write_text(broken, encoding="utf-8")
    with pytest.raises(RuleError):
        book.reload(history, T0)
    assert book.rules is before


def test_failed_reload_when_file_is_deleted_keeps_old_rules(tmp_path, history):
    path = tmp_path / "rules.toml"
    path.write_text(VALID.format(version=1), encoding="utf-8")
    book = RuleBook(path, history, T0)
    path.unlink()
    with pytest.raises(RuleError, match="cannot read"):
        book.reload(history, T0)
    assert book.rules[0].version == 1


def test_file_with_utf8_bom_is_accepted(tmp_path):
    # Windows 上的一些编辑器（如 PowerShell 5.1 的 Set-Content）会写入 BOM
    path = tmp_path / "rules.toml"
    path.write_text(VALID.format(version=1), encoding="utf-8-sig")
    assert path.read_bytes().startswith(b"\xef\xbb\xbf")
    assert load_rules(path)[0].id == "default"


# ---------- 版本号保护：同一版本内容不能变，版本号只能往上走 ----------

def edited(version):
    """内容和 VALID 不同（多排除一个标签）的同名规则。"""
    return VALID.format(version=version).replace('["pod"]', '["pod", "host"]')


@pytest.fixture
def book(tmp_path, history):
    path = tmp_path / "rules.toml"
    path.write_text(VALID.format(version=1), encoding="utf-8")
    return RuleBook(path, history, T0)


def test_reload_same_file_again_is_allowed(book, history):
    book.reload(history, T0 + timedelta(minutes=1))
    assert book.rules[0].version == 1


def test_changing_content_without_bumping_version_is_rejected(book, history):
    before = book.rules
    book.path.write_text(edited(1), encoding="utf-8")
    with pytest.raises(RuleError, match="version 1 was already loaded with different content"):
        book.reload(history, T0)
    assert book.rules is before


@pytest.mark.parametrize("field_change", [
    ('priority = 0', 'priority = 5'),                 # priority 也算内容
    ('exclude_labels = ["pod"]', 'include_labels = ["pod"]'),  # include / exclude 互换
])
def test_any_content_field_counts_as_a_change(book, history, field_change):
    book.path.write_text(VALID.format(version=1).replace(*field_change), encoding="utf-8")
    with pytest.raises(RuleError, match="different content"):
        book.reload(history, T0)


def test_label_order_is_not_a_change(book, history):
    book.path.write_text(edited(2), encoding="utf-8")
    book.reload(history, T0)
    book.path.write_text(edited(2).replace('["pod", "host"]', '["host", "pod"]'), encoding="utf-8")
    book.reload(history, T0)  # 同样的标签集合，只是顺序不同
    assert book.rules[0].version == 2


def test_bumping_version_allows_new_content(book, history):
    book.path.write_text(edited(2), encoding="utf-8")
    book.reload(history, T0)
    assert book.rules[0].exclude_labels == frozenset({"pod", "host"})


def test_version_cannot_go_back(book, history):
    book.path.write_text(edited(2), encoding="utf-8")
    book.reload(history, T0)
    # 即使回到第 1 版原封不动的内容，也不允许：版本号只能往上走
    book.path.write_text(VALID.format(version=1), encoding="utf-8")
    with pytest.raises(RuleError, match="lower than the already loaded version 2"):
        book.reload(history, T0)
    assert book.rules[0].version == 2


def test_history_survives_restart(tmp_path):
    """重启（新连接、新 RuleBook）后照样拦住"改内容不升版本"。"""
    db = str(tmp_path / "a.db")
    path = tmp_path / "rules.toml"
    path.write_text(VALID.format(version=1), encoding="utf-8")
    conn = connect(db)
    RuleBook(path, RuleHistoryRepository(conn), T0)
    conn.close()

    path.write_text(edited(1), encoding="utf-8")
    conn = connect(db)
    with pytest.raises(RuleError, match="different content"):
        RuleBook(path, RuleHistoryRepository(conn), T0 + timedelta(days=1))
    conn.close()


def test_history_keeps_first_loaded_content_and_time(book, history):
    book.path.write_text(edited(2), encoding="utf-8")
    book.reload(history, T0 + timedelta(hours=1))
    book.reload(history, T0 + timedelta(hours=2))  # 再次加载不覆盖登记时间
    known = history.known("fingerprint")
    assert set(known) == {("default", 1), ("default", 2)}
    assert '"pod"' in known[("default", 1)] and '"host"' not in known[("default", 1)]
    row = history._conn.execute(
        "SELECT first_loaded_at FROM rule_versions WHERE rule_id = 'default' AND version = 2"
    ).fetchone()
    assert row["first_loaded_at"].startswith("2026-12-10T10:00")


def test_removed_rule_cannot_return_with_old_version(tmp_path, history):
    """删掉一条规则后再加回来，版本号也不能低于删除前的版本。"""
    team = (
        '[[rules]]\nid = "team"\nversion = {v}\npriority = 10\n'
        'scope = {{ service = "checkout-api" }}\ninclude_labels = ["region"]\n'
    )
    path = tmp_path / "rules.toml"
    path.write_text(VALID.format(version=1) + team.format(v=3), encoding="utf-8")
    book = RuleBook(path, history, T0)
    path.write_text(VALID.format(version=1), encoding="utf-8")  # 删掉 team
    book.reload(history, T0)
    path.write_text(VALID.format(version=1) + team.format(v=1), encoding="utf-8")
    with pytest.raises(RuleError, match="versions only go up"):
        book.reload(history, T0)


def test_history_is_per_kind(history):
    history.register("correlate", [("default", 5, "{}")], T0)
    assert history.known("fingerprint") == {}
