"""关联规则：控制关联引擎的参数（重开窗口，之后还有 8b 聚合、8c 静默期、8d flapping）。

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
"""

import json
from dataclasses import dataclass, fields
from datetime import timedelta
from pathlib import Path
from typing import Any

from alert_triage import rulebase
from alert_triage.rulebase import RuleError, Scope

# 规则自己的参数字段（除 id / version / priority / scope 外）
SETTING_KEYS = ("reopen_window_minutes", "quiet_minutes")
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


@dataclass(frozen=True)
class CorrelateSettings:
    """一条告警实际生效的关联参数，以及选中的规则（事件记录它，根目录第 13 条）。"""

    rule_id: str
    rule_version: int
    reopen_window: timedelta
    quiet: timedelta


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

    return CorrelateSettings(
        rule_id=rule.id,
        rule_version=rule.version,
        reopen_window=timedelta(minutes=value("reopen_window_minutes")),
        quiet=timedelta(minutes=value("quiet_minutes")),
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
    return rules


def _parse_rule(raw: Any, index: int) -> CorrelateRule:
    where = rulebase.check_common(raw, index, RULE_KEYS)
    return CorrelateRule(
        id=raw["id"],
        version=raw["version"],
        priority=raw["priority"],
        scope=rulebase.parse_scope(raw.get("scope"), where),
        **{key: _minutes(raw, key, where) for key in SETTING_KEYS},
    )


def _minutes(raw: dict, key: str, where: str) -> int | None:
    """可选的分钟数参数：没写返回 None（取全局规则的值），写了必须是 >= 1 的整数。"""
    if key not in raw:
        return None
    value = rulebase.int_field(raw, key, where)
    if value < 1:
        raise RuleError(f"{where}: '{key}' must be >= 1")
    return value
