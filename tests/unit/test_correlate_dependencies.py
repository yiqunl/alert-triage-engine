"""二级关联的依赖图：加载校验、传递依赖、环检测、版本号保护。"""

from datetime import datetime, timezone
from pathlib import Path

import pytest

from alert_triage.correlate.dependencies import RuleBook, graph_content, load_graph, parse_graph
from alert_triage.rulebase import RuleError
from alert_triage.storage.rules import RuleHistoryRepository
from alert_triage.storage.sqlite import connect

DEFAULT_GRAPH = Path(__file__).parents[2] / "rules" / "dependencies.toml"
T0 = datetime(2026, 12, 11, 9, 0, tzinfo=timezone.utc)


def graph(depends_on, **overrides):
    data = {"version": 1, "link_window_minutes": 15, "depends_on": depends_on}
    data.update(overrides)
    return parse_graph(data)


# ---------- 合法的依赖图 ----------

def test_default_graph_file_is_valid():
    g = load_graph(DEFAULT_GRAPH)
    assert g.upstream_of("gateway") == {"checkout-api", "search-api", "orders-db", "payments", "search-index"}
    assert g.upstream_of("checkout-api") == {"orders-db", "payments"}


def test_service_without_dependencies_has_no_upstream():
    g = graph({"app": ["db"]})
    assert g.upstream_of("db") == frozenset()       # 被依赖、自己不依赖别人
    assert g.upstream_of("unknown") == frozenset()  # 图里没有的服务


def test_indirect_dependencies_are_included():
    g = graph({"gateway": ["app"], "app": ["db"]})
    assert g.upstream_of("gateway") == {"app", "db"}


def test_diamond_dependencies():
    """gateway 经两条路径都依赖 db：db 只出现一次，不是环。"""
    g = graph({"gateway": ["app1", "app2"], "app1": ["db"], "app2": ["db"]})
    assert g.upstream_of("gateway") == {"app1", "app2", "db"}


def test_link_window():
    assert graph({}, link_window_minutes=20).link_window.total_seconds() == 20 * 60


# ---------- 不合法的依赖图 ----------

@pytest.mark.parametrize(("depends_on", "message"), [
    ({"a": ["b"], "b": ["a"]}, r"cycle a -> b -> a"),
    ({"a": ["b"], "b": ["c"], "c": ["a"]}, r"cycle a -> b -> c -> a"),
    ({"a": ["a"]}, "cannot depend on itself"),
    ({"a": "b"}, "distinct, non-empty"),
    ({"a": ["b", "b"]}, "distinct, non-empty"),
    ({"a": [""]}, "distinct, non-empty"),
    ({"a": [1]}, "distinct, non-empty"),
])
def test_invalid_dependencies_are_rejected(depends_on, message):
    with pytest.raises(RuleError, match=message):
        graph(depends_on)


@pytest.mark.parametrize(("data", "message"), [
    ({"version": 1, "link_window_minutes": 15, "depends_on": {}, "extra": 1}, "unknown keys"),
    ({"version": 1, "depends_on": {}}, r"missing keys \['link_window_minutes'\]"),
    ({"version": 0, "link_window_minutes": 15, "depends_on": {}}, "'version' must be >= 1"),
    ({"version": 1, "link_window_minutes": 0, "depends_on": {}}, "'link_window_minutes' must be >= 1"),
    ({"version": 1, "link_window_minutes": True, "depends_on": {}}, "must be an integer"),
    ({"version": 1, "link_window_minutes": 15, "depends_on": ["a"]}, "'depends_on' must be a table"),
])
def test_invalid_graph_files_are_rejected(data, message):
    with pytest.raises(RuleError, match=message):
        parse_graph(data)


def test_invalid_toml_is_rejected(tmp_path):
    path = tmp_path / "dependencies.toml"
    path.write_text("version = ", encoding="utf-8")
    with pytest.raises(RuleError, match="invalid TOML"):
        load_graph(path)


# ---------- 版本号保护 ----------

def test_dependency_order_is_not_a_content_change():
    assert graph_content(graph({"a": ["b", "c"]})) == graph_content(graph({"a": ["c", "b"]}))


def test_changing_the_graph_without_bumping_version_is_rejected(tmp_path):
    conn = connect(":memory:")
    history = RuleHistoryRepository(conn)
    path = tmp_path / "dependencies.toml"
    text = DEFAULT_GRAPH.read_text(encoding="utf-8")
    path.write_text(text, encoding="utf-8")
    book = RuleBook(path, history, T0)

    edited = text.replace('search-api = ["search-index"]', 'search-api = ["search-index", "orders-db"]')
    path.write_text(edited, encoding="utf-8")
    with pytest.raises(RuleError, match="bump the version"):
        book.reload(history, T0)
    assert "orders-db" not in book.graph.upstream_of("search-api")  # 旧图仍然生效

    path.write_text(edited.replace("version = 1", "version = 2"), encoding="utf-8")
    book.reload(history, T0)
    assert "orders-db" in book.graph.upstream_of("search-api")
    assert set(history.known("dependencies")) == {("graph", 1), ("graph", 2)}
    conn.close()
