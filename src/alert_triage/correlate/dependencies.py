"""二级关联的静态依赖图（根目录第 4 条）：哪个服务调用 / 依赖哪个服务。

方向的约定（Colin 确认）：`A -> B` 表示 A 调用 / 依赖 B。故障逆着箭头传播——db 挂了，
调用它的 app、gateway 跟着报警。所以"上游"、"根因"指依赖链最底层的服务：
db 是父事件，app、gateway 是挂在它下面的子事件。

文件格式（TOML）：

    version = 1
    link_window_minutes = 15
    [depends_on]
    gateway = ["checkout-api"]
    checkout-api = ["orders-db", "payments"]

- version：和其他规则文件一样受版本号保护（内容变了必须升版本），历史记在 rule_versions 表。
- link_window_minutes：父事件必须在子事件开出前这么多分钟内开出才挂接（时间窗口为辅，第 3 条）。
- depends_on：每个服务直接依赖的服务；间接依赖由加载时算出。不允许依赖自己，不允许有环。

依赖图只有一份，在 RuleBook 里当作只有一条"规则"（id 固定为 "graph"）来持有：
版本号保护、`POST /rules/dependencies/reload`、/health 的展示都与其他规则文件共用。
"""

import json
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

from alert_triage import rulebase
from alert_triage.rulebase import RuleError

GRAPH_ID = "graph"
KEYS = {"version", "link_window_minutes", "depends_on"}


@dataclass(frozen=True)
class DependencyGraph:
    version: int
    link_window_minutes: int
    depends_on: dict[str, tuple[str, ...]]  # 直接依赖，按文件原样
    # 加载时算好的传递闭包：服务 -> 它直接或间接依赖的所有服务
    closure: dict[str, frozenset[str]]
    # 与其他规则一样的身份字段，供 RuleBook / summarize 使用
    id: str = GRAPH_ID
    priority: int = 0

    @property
    def link_window(self) -> timedelta:
        return timedelta(minutes=self.link_window_minutes)

    def upstream_of(self, service: str) -> frozenset[str]:
        """service 直接或间接依赖的所有服务（它的故障可能由这些服务引起）。"""
        return self.closure.get(service, frozenset())

    def downstream_of(self, service: str) -> frozenset[str]:
        """直接或间接依赖 service 的所有服务（service 的故障可能引起它们报警）。"""
        return frozenset(s for s, upstream in self.closure.items() if service in upstream)


class RuleBook(rulebase.RuleBook[DependencyGraph]):
    kind = "dependencies"

    def load(self, path: Path) -> tuple[DependencyGraph, ...]:
        return (load_graph(path),)

    def content(self, graph: DependencyGraph) -> str:
        return graph_content(graph)

    @property
    def graph(self) -> DependencyGraph:
        return self.rules[0]


def load_graph(path: str | Path) -> DependencyGraph:
    return parse_graph(rulebase.read_toml(path))


def parse_graph(data: Any) -> DependencyGraph:
    where = "dependency graph"
    if not isinstance(data, dict):
        raise RuleError(f"{where}: must be a table")
    unknown, missing = set(data) - KEYS, KEYS - set(data)
    if unknown:
        raise RuleError(f"{where}: unknown keys {sorted(unknown)}")
    if missing:
        raise RuleError(f"{where}: missing keys {sorted(missing)}")
    if rulebase.int_field(data, "version", where) < 1:
        raise RuleError(f"{where}: 'version' must be >= 1")
    if rulebase.int_field(data, "link_window_minutes", where) < 1:
        raise RuleError(f"{where}: 'link_window_minutes' must be >= 1")

    raw = data["depends_on"]
    if not isinstance(raw, dict):
        raise RuleError(f"{where}: 'depends_on' must be a table of service = [services]")
    depends_on: dict[str, tuple[str, ...]] = {}
    for service, targets in raw.items():
        if (
            not isinstance(targets, list)
            or not all(isinstance(t, str) and t for t in targets)
            or len(set(targets)) != len(targets)
        ):
            raise RuleError(f"{where}: '{service}' must list distinct, non-empty service names")
        if service in targets:
            raise RuleError(f"{where}: '{service}' cannot depend on itself")
        depends_on[service] = tuple(targets)

    return DependencyGraph(
        version=data["version"],
        link_window_minutes=data["link_window_minutes"],
        depends_on=depends_on,
        closure=_closure(depends_on),
    )


def graph_content(graph: DependencyGraph) -> str:
    """版本号保护比较的内容：时间窗 + 依赖关系（每个服务的依赖排序，顺序不同不算改内容）。"""
    content = {
        "link_window_minutes": graph.link_window_minutes,
        "depends_on": {s: sorted(t) for s, t in graph.depends_on.items()},
    }
    return json.dumps(content, sort_keys=True, ensure_ascii=False)


def _closure(depends_on: dict[str, tuple[str, ...]]) -> dict[str, frozenset[str]]:
    """每个服务的传递依赖。深度优先遍历，遇到环就报错（环会让"最上游"没有定义）。"""
    done: dict[str, frozenset[str]] = {}

    def visit(service: str, path: list[str]) -> frozenset[str]:
        if service in path:
            cycle = " -> ".join(path[path.index(service):] + [service])
            raise RuleError(f"dependency graph: cycle {cycle}")
        if service not in done:
            reachable: set[str] = set()
            for target in depends_on.get(service, ()):
                reachable.add(target)
                reachable |= visit(target, path + [service])
            done[service] = frozenset(reachable)
        return done[service]

    for service in depends_on:
        visit(service, [])
    return done
