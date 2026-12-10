"""关联规则：控制关联引擎的参数（重开窗口、8b 聚合、8c 静默期、8d flapping）。

规则文件的公共部分（scope、priority、规则集校验、版本号保护、重新加载）在 alert_triage.rulebase，
与指纹规则相同。和指纹规则的一点不同：**服务规则里没写的字段，取全局规则的值**——
否则一个服务想开启聚合，就得把所有默认值抄一遍。只回退到全局规则，不在服务规则之间层层继承，
"这条告警用的是什么参数"一眼能看出来。所以全局规则必须写全所有字段。

每个增量只加当时用得到的字段。文件格式（TOML）：

    [[rules]]
    id = "default"
    version = 1
    priority = 0
    scope = { global = true }
    reopen_window_minutes = 30
    quiet_minutes = 5
    min_members = 0          # 8b 聚合：0 = 不启用
    hold_minutes = 30
    escalate = []            # 阶梯：[[成员数, 级别], ...]，如 [[10, "P2"], [30, "P1"]]
    flap_window_minutes = 30 # 8d flapping
    flap_threshold = 3       # 0 = 不启用
    flap_expire_minutes = 60
"""

import json
from dataclasses import dataclass, fields
from datetime import timedelta
from pathlib import Path
from typing import Any

from alert_triage import rulebase
from alert_triage.incidents.model import SEVERITY_ORDER as SEVERITIES  # 从低到高
from alert_triage.rulebase import RuleError, Scope

# 规则自己的参数字段（除 id / version / priority / scope 外）
SETTING_KEYS = (
    "reopen_window_minutes", "quiet_minutes",
    "min_members", "hold_minutes", "escalate",
    "flap_window_minutes", "flap_threshold", "flap_expire_minutes",
)
RULE_KEYS = rulebase.COMMON_KEYS | set(SETTING_KEYS)


@dataclass(frozen=True)
class CorrelateRule:
    id: str
    version: int
    priority: int
    scope: Scope
    # None 表示没写，取全局规则的值（全局规则必须写全）
    reopen_window_minutes: int | None = None
    quiet_minutes: int | None = None  # 8c：事件的告警全部恢复后，静默多久才关闭
    # 8b 聚合：同时 firing 的不同成员数达到 min_members 才开事件（0 = 不启用）；
    # 单个成员持续 firing 满 hold_minutes 也开；escalate 按成员数升级严重度
    min_members: int | None = None
    hold_minutes: int | None = None
    escalate: tuple[tuple[int, str], ...] | None = None
    # 8d flapping：同一成员 flap_window_minutes 内 firing flap_threshold 次 -> 事件标记 flapping
    # （0 = 不启用）；标记满 flap_expire_minutes 仍在抖动，提醒一次
    flap_window_minutes: int | None = None
    flap_threshold: int | None = None
    flap_expire_minutes: int | None = None


@dataclass(frozen=True)
class Flapping:
    """8d flapping 参数（只有 flap_threshold > 0 时才有）。"""

    window: timedelta
    threshold: int
    expire: timedelta


@dataclass(frozen=True)
class Aggregation:
    """8b 聚合参数（只有 min_members > 0 时才有）。"""

    min_members: int
    hold: timedelta
    escalate: tuple[tuple[int, str], ...]

    def severity_for(self, members: int) -> str | None:
        """成员数对应的阶梯级别；还没到第一级返回 None。"""
        reached = [severity for threshold, severity in self.escalate if members >= threshold]
        return reached[-1] if reached else None


@dataclass(frozen=True)
class CorrelateSettings:
    """一条告警实际生效的关联参数，以及选中的规则（事件记录它，根目录第 13 条）。"""

    rule_id: str
    rule_version: int
    reopen_window: timedelta
    quiet: timedelta
    aggregation: Aggregation | None  # None = 不聚合，第一条 firing 就开事件（8a）
    flapping: Flapping | None  # None = 不检测 flapping


class RuleBook(rulebase.RuleBook[CorrelateRule]):
    kind = "correlate"

    def load(self, path: Path) -> tuple[CorrelateRule, ...]:
        return load_rules(path)

    def content(self, rule: CorrelateRule) -> str:
        return rule_content(rule)


def settings_for(labels: dict[str, str], rules: tuple[CorrelateRule, ...]) -> CorrelateSettings:
    """选出告警适用的规则；规则里没写的参数取全局规则的值。"""
    rule = rulebase.select_rule(labels, rules)
    fallback = rulebase.global_rule(rules)

    def value(name: str) -> Any:
        own = getattr(rule, name)
        return own if own is not None else getattr(fallback, name)

    aggregation = None
    if value("min_members") > 0:
        aggregation = Aggregation(
            min_members=value("min_members"),
            hold=timedelta(minutes=value("hold_minutes")),
            escalate=value("escalate"),
        )
    flapping = None
    if value("flap_threshold") > 0:
        flapping = Flapping(
            window=timedelta(minutes=value("flap_window_minutes")),
            threshold=value("flap_threshold"),
            expire=timedelta(minutes=value("flap_expire_minutes")),
        )
    return CorrelateSettings(
        rule_id=rule.id,
        rule_version=rule.version,
        reopen_window=timedelta(minutes=value("reopen_window_minutes")),
        quiet=timedelta(minutes=value("quiet_minutes")),
        aggregation=aggregation,
        flapping=flapping,
    )


def load_rules(path: str | Path) -> tuple[CorrelateRule, ...]:
    return _parse_tables(rulebase.load_toml(path))


def parse_rules(data: Any) -> tuple[CorrelateRule, ...]:
    return _parse_tables(rulebase.rule_tables(data))


def rule_content(rule: CorrelateRule) -> str:
    """规则内容（除 id、version 外的全部字段）的规范化 JSON，用于版本号保护。

    没写的参数（None）不放进内容：以后新增参数时，没用到它的已有规则内容不变，
    不会被误判成"改了内容却没升版本"。
    """
    content = {
        f.name: getattr(rule, f.name)
        for f in fields(rule)
        if f.name not in ("id", "version", "scope") and getattr(rule, f.name) is not None
    }
    content["scope"] = {"service": rule.scope.service, "alertname": rule.scope.alertname}
    return json.dumps(content, sort_keys=True, ensure_ascii=False)


def _parse_tables(tables: list[dict]) -> tuple[CorrelateRule, ...]:
    rules = rulebase.check_rule_set([_parse_rule(raw, index) for index, raw in enumerate(tables)])
    fallback = rulebase.global_rule(rules)
    missing = [key for key in SETTING_KEYS if getattr(fallback, key) is None]
    if missing:
        raise RuleError(f"global rule '{fallback.id}' must set every setting, missing {missing}")
    for rule in rules:
        _check_aggregation(rule, fallback)
    return rules


def _check_aggregation(rule: CorrelateRule, fallback: CorrelateRule) -> None:
    """按回退之后实际生效的值检查聚合参数是否自洽（服务规则可能只写了其中一部分）。"""
    def value(name: str) -> Any:
        own = getattr(rule, name)
        return own if own is not None else getattr(fallback, name)

    min_members, escalate = value("min_members"), value("escalate")
    if min_members == 0 and escalate:
        raise RuleError(f"rule '{rule.id}': 'escalate' needs aggregation ('min_members' >= 2)")
    if escalate and escalate[0][0] < min_members:
        raise RuleError(f"rule '{rule.id}': 'escalate' thresholds must be >= 'min_members' ({min_members})")


def _parse_rule(raw: Any, index: int) -> CorrelateRule:
    where = rulebase.check_common(raw, index, RULE_KEYS)
    return CorrelateRule(
        id=raw["id"],
        version=raw["version"],
        priority=raw["priority"],
        scope=rulebase.parse_scope(raw.get("scope"), where),
        reopen_window_minutes=_minutes(raw, "reopen_window_minutes", where),
        quiet_minutes=_minutes(raw, "quiet_minutes", where),
        min_members=_off_or_count(raw, "min_members", where),
        hold_minutes=_minutes(raw, "hold_minutes", where),
        escalate=_escalate(raw, where),
        flap_window_minutes=_minutes(raw, "flap_window_minutes", where),
        flap_threshold=_off_or_count(raw, "flap_threshold", where),
        flap_expire_minutes=_minutes(raw, "flap_expire_minutes", where),
    )


def _off_or_count(raw: dict, key: str, where: str) -> int | None:
    """开关式的计数阈值（min_members、flap_threshold）：0 = 不启用；启用时至少 2
    （1 个成员就开事件等于不聚合，firing 1 次就算抖动没有意义）。"""
    if key not in raw:
        return None
    value = rulebase.int_field(raw, key, where)
    if value < 0 or value == 1:
        raise RuleError(f"{where}: '{key}' must be 0 (off) or >= 2")
    return value


def _escalate(raw: dict, where: str) -> tuple[tuple[int, str], ...] | None:
    """阶梯 [[成员数, 级别], ...]：成员数严格递增，级别严格变高。"""
    if "escalate" not in raw:
        return None
    steps = raw["escalate"]
    if not isinstance(steps, list):
        raise RuleError(f"{where}: 'escalate' must be a list of [members, severity]")
    parsed = []
    for step in steps:
        if (
            not isinstance(step, list) or len(step) != 2
            or not isinstance(step[0], int) or isinstance(step[0], bool) or step[0] < 2
            or step[1] not in SEVERITIES
        ):
            raise RuleError(
                f"{where}: each 'escalate' step must be [members >= 2, one of {list(SEVERITIES)}], got {step!r}"
            )
        parsed.append((step[0], step[1]))
    for (low, low_sev), (high, high_sev) in zip(parsed, parsed[1:]):
        if high <= low or SEVERITIES.index(high_sev) <= SEVERITIES.index(low_sev):
            raise RuleError(f"{where}: 'escalate' steps must go up in both members and severity")
    return tuple(parsed)


def _minutes(raw: dict, key: str, where: str) -> int | None:
    """可选的分钟数参数：没写返回 None（取全局规则的值），写了必须是 >= 1 的整数。"""
    if key not in raw:
        return None
    value = rulebase.int_field(raw, key, where)
    if value < 1:
        raise RuleError(f"{where}: '{key}' must be >= 1")
    return value
