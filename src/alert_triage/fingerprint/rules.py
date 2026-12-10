"""指纹规则文件的加载与校验。

规则文件是系统边界（团队提需求、人工修改），所以这里严格校验：
任何不合法都直接报错，并指出是哪条规则、哪个字段。宁可加载失败，也不带着
有歧义的规则运行。

文件格式（TOML）：

    [[rules]]
    id = "default"
    version = 1
    priority = 0
    scope = { global = true }
    exclude_labels = ["instance", "pod"]

版本规则：同一个 (id, version) 内容一旦加载过就不能再变，要改内容必须升版本号；
版本号只能往上走。加载过的版本记在数据库里（storage/rules.py），重启后照样检查。
"""

import json
import tomllib
from datetime import datetime
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

RULE_KIND = "fingerprint"  # 在规则历史表里的类别名
RULE_KEYS = {"id", "version", "priority", "scope", "include_labels", "exclude_labels"}


class RuleError(ValueError):
    """规则文件不合法。"""


@dataclass(frozen=True)
class Scope:
    """规则作用范围，只有三种形态：全局、某个服务、某个服务的某个告警名。"""

    service: str | None = None  # None 表示全局
    alertname: str | None = None

    @property
    def is_global(self) -> bool:
        return self.service is None


@dataclass(frozen=True)
class FingerprintRule:
    id: str
    version: int
    priority: int
    scope: Scope
    # 二选一：include 表示"只用这些"，exclude 表示"除了这些都用"
    include_labels: frozenset[str] | None = None
    exclude_labels: frozenset[str] | None = None


class RuleHistory(Protocol):
    """规则历史的读写接口，由 storage.rules.RuleHistoryRepository 实现。"""

    def known(self, kind: str) -> dict[tuple[str, int], str]: ...

    def register(self, kind: str, entries: list[tuple[str, int, str]], now: datetime) -> None: ...


class RuleBook:
    """持有当前生效的规则，支持手动重新加载。

    启动时规则文件不合法就直接失败（服务不带着坏规则启动）。
    重新加载时先完整校验新文件（含版本历史检查），通过才登记历史并整体替换；
    失败则抛 RuleError，旧规则保持生效，绝不进入"没有规则"或"只换了一半"的状态。

    history 每次调用时传入而不是保存下来：SQLite 连接不能跨线程，启动时和处理请求时
    用的不是同一个连接。
    """

    def __init__(self, path: str | Path, history: RuleHistory, now: datetime):
        self.path = Path(path)
        self.rules = _load_and_register(self.path, history, now)

    def reload(self, history: RuleHistory, now: datetime) -> None:
        new_rules = _load_and_register(self.path, history, now)  # 失败在这里抛出，不会替换
        self.rules = new_rules


def _load_and_register(path: Path, history: RuleHistory, now: datetime) -> tuple[FingerprintRule, ...]:
    rules = load_rules(path)
    check_history(rules, history.known(RULE_KIND))
    history.register(RULE_KIND, [(r.id, r.version, rule_content(r)) for r in rules], now)
    return rules


def rule_content(rule: FingerprintRule) -> str:
    """规则内容（除 id、version 外的全部字段）的规范化 JSON，用来判断"内容变没变"。

    priority 和 scope 也算内容：它们改变的是"哪些告警用这条规则"，同样影响归类结果。
    """
    return json.dumps(
        {
            "priority": rule.priority,
            "scope": {"service": rule.scope.service, "alertname": rule.scope.alertname},
            "include_labels": sorted(rule.include_labels) if rule.include_labels is not None else None,
            "exclude_labels": sorted(rule.exclude_labels) if rule.exclude_labels is not None else None,
        },
        sort_keys=True,
        ensure_ascii=False,
    )


def check_history(rules: tuple[FingerprintRule, ...], known: dict[tuple[str, int], str]) -> None:
    """对照已加载过的版本检查：内容变了必须升版本，版本号不能回退。"""
    for rule in rules:
        previous = known.get((rule.id, rule.version))
        if previous is not None and previous != rule_content(rule):
            raise RuleError(
                f"rule '{rule.id}': version {rule.version} was already loaded with different "
                f"content; bump the version to change it"
            )
        latest = max((v for (rule_id, v) in known if rule_id == rule.id), default=0)
        if rule.version < latest:
            raise RuleError(
                f"rule '{rule.id}': version {rule.version} is lower than the already loaded "
                f"version {latest}; versions only go up"
            )


def load_rules(path: str | Path) -> tuple[FingerprintRule, ...]:
    """读取并校验规则文件。任何问题都抛 RuleError（包括文件读不到、TOML 语法错误）。"""
    try:
        # utf-8-sig：Windows 上的一些编辑器保存时会在文件开头加 BOM，tomllib 不接受 BOM
        with open(path, encoding="utf-8-sig") as f:
            data = tomllib.loads(f.read())
    except OSError as exc:
        raise RuleError(f"cannot read rules file {path}: {exc}") from None
    except tomllib.TOMLDecodeError as exc:
        raise RuleError(f"invalid TOML in {path}: {exc}") from None
    return parse_rules(data)


def parse_rules(data: Any) -> tuple[FingerprintRule, ...]:
    """校验已解析的规则数据，返回按 priority 从高到低排序的规则。"""
    if not isinstance(data, dict) or set(data) != {"rules"} or not isinstance(data["rules"], list):
        raise RuleError("rules file must contain only a [[rules]] list")

    rules = [_parse_rule(raw, index) for index, raw in enumerate(data["rules"])]
    _check_rule_set(rules)
    return tuple(sorted(rules, key=lambda r: r.priority, reverse=True))


def _parse_rule(raw: Any, index: int) -> FingerprintRule:
    where = f"rules[{index}]"
    if not isinstance(raw, dict):
        raise RuleError(f"{where}: must be a table")
    if isinstance(raw.get("id"), str) and raw["id"]:
        where = f"rule '{raw['id']}' ({where})"
    else:
        raise RuleError(f"{where}: 'id' must be a non-empty string")

    unknown = set(raw) - RULE_KEYS
    if unknown:
        raise RuleError(f"{where}: unknown keys {sorted(unknown)}")

    version = _int_field(raw, "version", where)
    if version < 1:
        raise RuleError(f"{where}: 'version' must be >= 1")
    priority = _int_field(raw, "priority", where)

    has_include = "include_labels" in raw
    if has_include == ("exclude_labels" in raw):
        raise RuleError(f"{where}: exactly one of include_labels / exclude_labels is required")
    field = "include_labels" if has_include else "exclude_labels"
    labels = _label_list(raw[field], field, where)

    return FingerprintRule(
        id=raw["id"],
        version=version,
        priority=priority,
        scope=_parse_scope(raw.get("scope"), where),
        include_labels=labels if has_include else None,
        exclude_labels=None if has_include else labels,
    )


def _int_field(raw: dict, field: str, where: str) -> int:
    value = raw.get(field)
    # bool 是 int 的子类，要单独排除
    if isinstance(value, bool) or not isinstance(value, int):
        raise RuleError(f"{where}: '{field}' must be an integer")
    return value


def _label_list(value: Any, field: str, where: str) -> frozenset[str]:
    # 空列表是合法的：include_labels = [] 表示只按 service + alertname 聚合（最粗）
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise RuleError(f"{where}: '{field}' must be a list of non-empty strings")
    if len(set(value)) != len(value):
        raise RuleError(f"{where}: '{field}' contains duplicates")
    return frozenset(value)


def _parse_scope(raw: Any, where: str) -> Scope:
    if raw == {"global": True}:
        return Scope()
    if isinstance(raw, dict) and set(raw) in ({"service"}, {"service", "alertname"}):
        values = list(raw.values())
        if all(isinstance(v, str) and v for v in values):
            return Scope(service=raw["service"], alertname=raw.get("alertname"))
    raise RuleError(
        f"{where}: 'scope' must be {{ global = true }}, {{ service = \"...\" }} "
        f"or {{ service = \"...\", alertname = \"...\" }}"
    )


def _check_rule_set(rules: list[FingerprintRule]) -> None:
    """跨规则的校验：保证任何告警都恰好能选出一条规则，且选择没有歧义。"""
    ids = [r.id for r in rules]
    duplicates = sorted({i for i in ids if ids.count(i) > 1})
    if duplicates:
        raise RuleError(f"duplicate rule ids: {duplicates}")

    global_rules = [r for r in rules if r.scope.is_global]
    if len(global_rules) != 1:
        # 恰好一条全局规则：保证每条告警都有规则兜底，也不会有永远用不上的全局规则
        raise RuleError(f"exactly one global rule is required, found {len(global_rules)}")
    fallback = global_rules[0]

    service_rules = [r for r in rules if not r.scope.is_global]
    for rule in service_rules:
        if rule.priority <= fallback.priority:
            raise RuleError(
                f"rule '{rule.id}': priority {rule.priority} must be higher than "
                f"the global rule '{fallback.id}' ({fallback.priority})"
            )

    seen_scopes: dict[Scope, str] = {}
    seen_priorities: dict[tuple[str, int], str] = {}
    for rule in service_rules:
        if rule.scope in seen_scopes:
            raise RuleError(f"rules '{seen_scopes[rule.scope]}' and '{rule.id}' have the same scope")
        seen_scopes[rule.scope] = rule.id

        # 同一服务的规则可能同时匹配一条告警，priority 相同就无法决定用哪条
        key = (rule.scope.service, rule.priority)
        if key in seen_priorities:
            raise RuleError(
                f"rules '{seen_priorities[key]}' and '{rule.id}' share priority "
                f"{rule.priority} within service '{rule.scope.service}'"
            )
        seen_priorities[key] = rule.id
