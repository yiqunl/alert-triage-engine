"""规则文件的公共部分：指纹规则和关联规则共用（根目录第 13 条）。

每类规则（fingerprint、correlate）只定义自己的字段；下面这些对所有规则都一样：

- 文件格式：TOML，只有一个 [[rules]] 列表；每条规则有 id、version、priority、scope。
- scope 只有三种：{ global = true }、{ service = "x" }、{ service = "x", alertname = "y" }。
- 规则集校验：id 不重复；恰好一条全局规则且 priority 最低（兜底）；同一 scope 只能有一条；
  同一服务内 priority 不能重复（否则选择有歧义）。
- 选规则：scope 匹配的规则里取 priority 最大的一条。
- 版本号保护：同一个 (id, version) 加载过后内容不能再变，版本号只能往上走；历史存在数据库里
  （storage/rules.py），重启后照样检查。
- RuleBook：持有当前生效的规则，支持手动重新加载；新文件完整校验通过才整体替换。

规则文件是系统边界（团队提需求、人工修改），所以严格校验：任何不合法都直接报错，
并指出是哪条规则、哪个字段。宁可加载失败，也不带着有歧义的规则运行。
"""

import tomllib
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Generic, Protocol, TypeVar

COMMON_KEYS = {"id", "version", "priority", "scope"}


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

    def matches(self, labels: dict[str, str]) -> bool:
        if self.is_global:
            return True
        if labels.get("service") != self.service:
            return False
        return self.alertname is None or labels.get("alertname") == self.alertname


class Rule(Protocol):
    """各类规则都有的字段。"""

    id: str
    version: int
    priority: int
    scope: Scope


R = TypeVar("R", bound=Rule)


# ---------- 读文件与逐字段校验 ----------

def load_toml(path: str | Path) -> list[dict]:
    """读取规则文件，返回 [[rules]] 里的每张表。任何问题都抛 RuleError。"""
    return rule_tables(read_toml(path))


def read_toml(path: str | Path) -> dict:
    """读取并解析 TOML 文件（依赖图这类不是 [[rules]] 列表的配置也用它）。"""
    try:
        # utf-8-sig：Windows 上的一些编辑器保存时会在文件开头加 BOM，tomllib 不接受 BOM
        with open(path, encoding="utf-8-sig") as f:
            return tomllib.loads(f.read())
    except OSError as exc:
        raise RuleError(f"cannot read rules file {path}: {exc}") from None
    except tomllib.TOMLDecodeError as exc:
        raise RuleError(f"invalid TOML in {path}: {exc}") from None


def rule_tables(data: Any) -> list[dict]:
    if not isinstance(data, dict) or set(data) != {"rules"} or not isinstance(data["rules"], list):
        raise RuleError("rules file must contain only a [[rules]] list")
    return data["rules"]


def check_common(raw: Any, index: int, allowed_keys: set[str]) -> str:
    """校验一条规则的表结构和 id，返回用于报错的位置描述。"""
    where = f"rules[{index}]"
    if not isinstance(raw, dict):
        raise RuleError(f"{where}: must be a table")
    if not (isinstance(raw.get("id"), str) and raw["id"]):
        raise RuleError(f"{where}: 'id' must be a non-empty string")
    where = f"rule '{raw['id']}' ({where})"

    unknown = set(raw) - allowed_keys
    if unknown:
        raise RuleError(f"{where}: unknown keys {sorted(unknown)}")
    if int_field(raw, "version", where) < 1:
        raise RuleError(f"{where}: 'version' must be >= 1")
    int_field(raw, "priority", where)
    return where


def int_field(raw: dict, field: str, where: str) -> int:
    value = raw.get(field)
    # bool 是 int 的子类，要单独排除
    if isinstance(value, bool) or not isinstance(value, int):
        raise RuleError(f"{where}: '{field}' must be an integer")
    return value


def parse_scope(raw: Any, where: str) -> Scope:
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


# ---------- 规则集校验与选择 ----------

def check_rule_set(rules: list[R]) -> tuple[R, ...]:
    """跨规则的校验：保证任何告警都恰好能选出一条规则，且选择没有歧义。

    返回按 priority 从高到低排序的规则。
    """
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
    seen_priorities: dict[tuple[str | None, int], str] = {}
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

    return tuple(sorted(rules, key=lambda r: r.priority, reverse=True))


def select_rule(labels: dict[str, str], rules: tuple[R, ...]) -> R:
    """返回 scope 匹配的规则中 priority 最大的一条。

    rules 来自 check_rule_set：已按 priority 从高到低排序，且恰好有一条全局规则兜底，
    所以总能找到。
    """
    for rule in rules:
        if rule.scope.matches(labels):
            return rule
    raise LookupError("no matching rule; rules must come from check_rule_set")


def global_rule(rules: tuple[R, ...]) -> R:
    return next(r for r in rules if r.scope.is_global)


# ---------- 版本号保护 ----------

class RuleHistory(Protocol):
    """规则历史的读写接口，由 storage.rules.RuleHistoryRepository 实现。"""

    def known(self, kind: str) -> dict[tuple[str, int], str]: ...

    def register(self, kind: str, entries: list[tuple[str, int, str]], now: datetime) -> None: ...


def check_history(rules: tuple[R, ...], known: dict[tuple[str, int], str], content: Callable[[R], str]) -> None:
    """对照已加载过的版本检查：内容变了必须升版本，版本号不能回退。"""
    for rule in rules:
        previous = known.get((rule.id, rule.version))
        if previous is not None and previous != content(rule):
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


class RuleBook(Generic[R]):
    """持有当前生效的规则，支持手动重新加载。各类规则的子类给出 kind、load 和 content。

    启动时规则文件不合法就直接失败（服务不带着坏规则启动）。
    重新加载时先完整校验新文件（含版本历史检查），通过才登记历史并整体替换；
    失败则抛 RuleError，旧规则保持生效，绝不进入"没有规则"或"只换了一半"的状态。

    history 每次调用时传入而不是保存下来：SQLite 连接不能跨线程，启动时和处理请求时
    用的不是同一个连接。
    """

    kind: str  # 在规则历史表里的类别名

    def __init__(self, path: str | Path, history: RuleHistory, now: datetime):
        self.path = Path(path)
        self.rules: tuple[R, ...] = self._load_and_register(history, now)

    def reload(self, history: RuleHistory, now: datetime) -> None:
        new_rules = self._load_and_register(history, now)  # 失败在这里抛出，不会替换
        self.rules = new_rules

    def load(self, path: Path) -> tuple[R, ...]:
        raise NotImplementedError

    def content(self, rule: R) -> str:
        raise NotImplementedError

    def _load_and_register(self, history: RuleHistory, now: datetime) -> tuple[R, ...]:
        rules = self.load(self.path)
        check_history(rules, history.known(self.kind), self.content)
        history.register(self.kind, [(r.id, r.version, self.content(r)) for r in rules], now)
        return rules


def summarize(rules: tuple[Rule, ...]) -> list[dict]:
    """/health 和重新加载接口里展示的规则摘要。"""
    return [{"id": r.id, "version": r.version, "priority": r.priority} for r in rules]
