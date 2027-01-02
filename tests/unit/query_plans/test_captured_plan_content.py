from __future__ import annotations

import json
from pathlib import Path

import pytest

from benchbox.core.query_plans.comparison import compare_query_plans
from benchbox.core.query_plans.parsers.clickhouse import ClickHouseQueryPlanParser
from benchbox.core.query_plans.parsers.databend import DatabendQueryPlanParser
from benchbox.core.query_plans.parsers.spark import SparkQueryPlanParser
from benchbox.core.results.query_plan_models import (
    FINGERPRINT_VERSION,
    JoinType,
    LogicalOperator,
    LogicalOperatorType,
    QueryPlanDAG,
)

pytestmark = [pytest.mark.unit, pytest.mark.medium]

_FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "query_plans"

_ENGINES = {
    "clickhouse": (ClickHouseQueryPlanParser, "clickhouse_chdb_actions_captured.json"),
    "spark": (SparkQueryPlanParser, "spark_shapes_captured.json"),
    "lakesail": (SparkQueryPlanParser, "lakesail_shapes_captured.json"),
    "databend": (DatabendQueryPlanParser, "databend_shapes_captured.json"),
}
_CHANGES = ("filter", "join", "agg", "group", "sort", "limit")


def _parse(engine: str, shape: str) -> QueryPlanDAG:
    parser, fixture = _ENGINES[engine]
    text = json.loads((_FIXTURES / fixture).read_text(encoding="utf-8"))["plans"][shape]
    dag = parser().parse_explain_output(shape, text)
    assert dag is not None
    return dag


def _nodes(operator: LogicalOperator) -> list[LogicalOperator]:
    return [operator, *(node for child in operator.children for node in _nodes(child))]


def _values(engine: str, shape: str, field: str) -> list:
    return [value for node in _nodes(_parse(engine, shape).logical_root) if (value := getattr(node, field)) is not None]


def _tables(engine: str, shape: str) -> set[str]:
    return set(_values(engine, shape, "table_name"))


@pytest.mark.parametrize("engine", _ENGINES)
def test_only_a_changed_query_changes_the_fingerprint(engine):
    base = _parse(engine, "base").plan_fingerprint

    assert _parse(engine, "again").plan_fingerprint == base
    assert [change for change in _CHANGES if _parse(engine, change).plan_fingerprint == base] == []


@pytest.mark.parametrize(
    ("engine", "condition", "predicate", "group_key", "aggregate", "sort_expr"),
    [
        (
            "clickhouse",
            "(__table1.o_custkey) = (__table2.c_custkey)",
            "greater(__table1.o_totalprice, 100)",
            "__table1.o_orderpriority",
            "sum(__table1.o_totalprice)",
            "__table1.o_orderpriority",
        ),
        (
            "spark",
            "o_custkey = c_custkey",
            "(o_totalprice > 100.00)",
            "o_orderpriority",
            "sum(o_totalprice)",
            "o_orderpriority NULLS FIRST",
        ),
        (
            "lakesail",
            "c_custkey = o_custkey",
            "o_totalprice > 100.00",
            "o_orderpriority",
            "sum(o.o_totalprice)",
            "o_orderpriority",
        ),
        (
            "databend",
            "c.c_custkey (#9) = o.o_custkey (#1)",
            "orders.o_totalprice (#3) > 100",
            "o_orderpriority",
            "sum(o_totalprice)",
            "o_orderpriority NULLS LAST",
        ),
    ],
)
def test_printed_step_details_are_stored(engine, condition, predicate, group_key, aggregate, sort_expr):
    assert JoinType.INNER in _values(engine, "base", "join_type")
    assert [condition] in _values(engine, "base", "join_conditions")
    assert any(predicate in text for filters in _values(engine, "base", "filter_expressions") for text in filters)
    assert [group_key] in _values(engine, "base", "group_by_keys")
    assert [aggregate] in _values(engine, "base", "aggregation_functions")
    assert [{"expr": sort_expr, "direction": "ASC"}] in _values(engine, "base", "sort_keys")
    assert 5 in _values(engine, "base", "limit_count")


def test_clickhouse_projection_actions_are_distinct_from_an_omitted_action_list():
    parser = ClickHouseQueryPlanParser()
    text = "Expression (Project names)\n  ReadFromMergeTree (default.orders)"
    actions = "Actions: INPUT : 0 -> __table1.amount UInt32 : 0\nPositions: 0\n"
    detailed = parser.parse_explain_output("1", text.replace("  Read", actions + "  Read"))
    saved = QueryPlanDAG.from_dict(detailed.to_dict())
    assert compare_query_plans(detailed, saved).plans_identical
    bare = parser.parse_explain_output("1", text)
    for left, right in ((saved, bare), (bare, saved)):
        result = compare_query_plans(left, right)
        assert not result.comparable and not result.plans_identical


def test_clickhouse_action_plans_stay_comparable_after_reload():
    plan = _parse("clickhouse", "base")
    restored = QueryPlanDAG.from_dict(plan.to_dict())
    assert compare_query_plans(plan, restored).plans_identical
    changed = compare_query_plans(restored, _parse("clickhouse", "filter"))
    assert changed.comparable and not changed.plans_identical


def test_every_clickhouse_tpch_plan_has_a_scan():
    assert [query for query in range(1, 23) if not _tables("clickhouse", f"q{query}")] == []


def test_clickhouse_tpch_fingerprints_are_distinct():
    assert len({_parse("clickhouse", f"q{query}").plan_fingerprint for query in range(1, 23)}) == 22


def test_clickhouse_lazy_column_steps_are_not_joins():
    lazy = [
        node
        for node in _nodes(_parse("clickhouse", "q2").logical_root)
        if node.physical_operator.operator_type == "JoinLazyColumnsStep"
    ]
    assert lazy
    assert {node.operator_type for node in lazy} == {LogicalOperatorType.OTHER}


@pytest.mark.parametrize("engine", ["spark", "lakesail"])
def test_file_scans_are_named_without_the_file_extension(engine):
    assert _tables(engine, "base") == {"orders", "customer"}


def test_lakesail_managed_tables_drop_the_random_directory_id():
    assert _tables("lakesail", "managed_base") == {"orders", "customer"}
    assert _tables("lakesail", "managed_multijoin") == {"orders", "customer", "nation"}


@pytest.mark.parametrize(
    ("engine", "shape", "limit", "offset"),
    [("spark", "offset", 7, 2), ("lakesail", "offset", 5, 2), ("databend", "offset", 5, 2)],
)
def test_printed_offset_is_stored(engine, shape, limit, offset):
    assert offset in _values(engine, shape, "offset_count")
    assert limit in _values(engine, shape, "limit_count")


@pytest.mark.parametrize(
    ("engine", "join_type", "condition"),
    [
        ("spark", JoinType.LEFT, "(n_nationkey > r_regionkey)"),
        ("lakesail", JoinType.RIGHT, "n_nationkey > r_regionkey"),
        ("databend", JoinType.LEFT, "CAST(n.n_nationkey (#0) AS Int32 NULL) > r.r_regionkey (#7)"),
    ],
)
def test_non_equality_join_condition_is_stored(engine, join_type, condition):
    assert join_type in _values(engine, "rangejoin", "join_type")
    assert any(condition in conditions for conditions in _values(engine, "rangejoin", "join_conditions"))


@pytest.mark.parametrize("engine", ["spark", "lakesail"])
def test_semi_and_anti_joins_keep_their_type(engine):
    assert _values(engine, "semi", "join_type") == [JoinType.SEMI]
    assert _values(engine, "anti", "join_type") == [JoinType.ANTI]


_CLICKHOUSE_MERGED_AGGREGATE = """MergingAggregated
Keys: __table1.a
Aggregates:
    sum(__table1.b)
      Function: sum(Int32) → Int64
      Arguments: __table1.b
    count()
      Function: count() → UInt64
      Arguments: none
  Union
    Aggregating
    Keys: __table1.a
    Aggregates:
        sum(__table1.b)
          Function: sum(Int32) → Int64
          Arguments: __table1.b
        count()
          Function: count() → UInt64
          Arguments: none
    Skip merging: 0
      ReadFromMergeTree (default.t)
      ReadType: Default
      Parts: 1
      Granules: 1
    ReadFromRemote (Read from remote replica)
"""


def test_clickhouse_keeps_the_steps_below_a_merged_aggregate():
    root = ClickHouseQueryPlanParser().parse_explain_output("q", _CLICKHOUSE_MERGED_AGGREGATE).logical_root

    assert root.aggregation_functions == ["sum(__table1.b)", "count()"]
    (union,) = root.children
    assert union.operator_type == LogicalOperatorType.UNION
    local, remote = union.children
    assert local.aggregation_functions == ["sum(__table1.b)", "count()"]
    assert [child.table_name for child in local.children] == ["default.t"]
    assert remote.operator_type == LogicalOperatorType.SCAN


def test_clickhouse_fill_description_is_not_a_step():
    raw = "Filling\n__table1.b ASC WITH FILL\n  Sorting (Sorting for ORDER BY)\n  Sort description: __table1.b ASC WITH FILL\n    ReadFromMergeTree (default.t)"
    root = ClickHouseQueryPlanParser().parse_explain_output("q", raw).logical_root

    (sort,) = root.children
    assert sort.operator_type == LogicalOperatorType.SORT
    assert [child.table_name for child in sort.children] == ["default.t"]


def test_clickhouse_window_functions_stay_on_the_window_step():
    nodes = _nodes(_parse("clickhouse", "window").logical_root)
    window = next(node for node in nodes if node.operator_type == LogicalOperatorType.WINDOW)
    assert [function.split("(")[0] for function in window.aggregation_functions or []] == ["sum", "count"]
    assert not {node.physical_operator.operator_type for node in nodes} & {"count", "Virtual"}


def test_clickhouse_read_in_order_sort_keeps_its_keys():
    assert [{"expr": "__table1.a", "direction": "DESC"}] in _values("clickhouse", "read_in_order", "sort_keys")


def test_clickhouse_literals_are_stored_without_type_suffixes():
    filters = [text for texts in _values("clickhouse", "base", "filter_expressions") for text in texts]
    assert any("greater(__table1.o_totalprice, 100)" in text for text in filters)
    literal_free = {_parse("clickhouse", shape).normalized_fingerprint for shape in ("base", "filter")}
    assert len(literal_free) == 1


def test_spark_truncated_filters_prevent_false_matches_after_reload():
    parser = SparkQueryPlanParser()
    scan = "PhotonProject [id#5]\n+- PhotonScan parquet db.orders[id#5] DataFilters: [{}], Format: parquet"
    filtered = parser.parse_explain_output("1", scan.format("isnotnull(id#5..."))
    saved = QueryPlanDAG.from_dict(filtered.to_dict())
    assert saved.logical_root.children[0].filter_expressions == ["..."]
    changed = parser.parse_explain_output("1", scan.format("(id#5 > 10..."))
    unfiltered = parser.parse_explain_output("1", scan.format(""))
    for left, right in ((changed, saved), (saved, unfiltered), (unfiltered, saved)):
        comparison = compare_query_plans(left, right)
        assert not comparison.comparable and not comparison.plans_identical
        assert "truncated scan filters" in comparison.summary
    assert compare_query_plans(unfiltered, unfiltered).plans_identical


@pytest.mark.parametrize(
    "step",
    [
        "PhotonProject [k#1, ... 2 more fields]",
        "PhotonGroupingAgg(keys=[k#1, ... 1 more field], functions=[sum(v#2)])",
        "PhotonAgg(keys=[], functions=[sum(v#2), ... 4 more fields])",
        "Project [concat(a#1, b#2, ... 5 more fields) AS label#3]",
        "Filter k#1 INSET 1, 2, ... 376 more fields",
        "Filter (k#1 INSET 1, 2, ... 376 more fields AND v#2 > 3)",
        "Filter k#1 INSET ... 2 more fields",
    ],
)
def test_shortened_spark_field_lists_cannot_establish_equality(step):
    parser = SparkQueryPlanParser()
    plan = parser.parse_explain_output("1", f"PhotonResultStage\n+- {step}")
    saved = QueryPlanDAG.from_dict(plan.to_dict())
    comparison = compare_query_plans(plan, saved)
    assert not comparison.comparable and not comparison.plans_identical
    assert "spark.sql.debug.maxToStringFields" in comparison.summary


def test_photon_global_aggregate_keeps_its_function():
    parser = SparkQueryPlanParser()
    text = "PhotonAgg(keys=[], functions=[sum(v#2)])\n+- PhotonScan parquet db.t[v#2]"
    total = parser.parse_explain_output("1", text)
    mean = parser.parse_explain_output("1", text.replace("sum", "avg"))
    assert total.logical_root.operator_type == LogicalOperatorType.AGGREGATE
    assert total.logical_root.aggregation_functions == ["sum(v)"]
    assert total.plan_fingerprint != mean.plan_fingerprint
    comparison = compare_query_plans(total, mean)
    assert comparison.comparable and not comparison.plans_identical


def test_spark_plan_from_an_earlier_fingerprint_version_cannot_match_after_reload():
    plan = _parse("spark", "base")
    stored = plan.to_dict()
    stored["fingerprint_version"] = 2
    legacy = QueryPlanDAG.from_dict(stored)
    result = compare_query_plans(legacy, plan)
    assert not result.comparable and f"version 2 vs {FINGERPRINT_VERSION}" in result.summary


def test_spark_truncated_scan_metadata_does_not_depend_on_column_ids():
    assert _parse("spark", "truncated").plan_fingerprint == _parse("spark", "truncated_later").plan_fingerprint


def test_spark_scan_with_a_cut_location_is_named_after_its_view():
    assert _tables("spark", "truncated") == {"orders"}


def _datafusion_frames():
    datafusion = pytest.importorskip("datafusion")
    ctx = datafusion.SessionContext()
    ctx.from_pydict({"o_cust": [1, 2, 3], "o_total": [50.0, 150.0, 250.0], "o_prio": ["a", "b", "a"]}, "orders")
    ctx.from_pydict({"c_key": [1, 2], "c_name": ["x", "y"]}, "customer")

    def build(threshold=100.0, how="inner", agg=datafusion.functions.sum, group="o_prio", ascending=True, limit=5):
        col, lit = datafusion.col, datafusion.lit
        frame = ctx.table("orders").filter(col("o_total") > lit(threshold))
        frame = frame.join(ctx.table("customer"), left_on="o_cust", right_on="c_key", how=how)
        frame = frame.aggregate([col(group)], [agg(col("o_total")).alias("s")])
        return frame.sort(col(group).sort(ascending=ascending)).limit(limit)

    return build


@pytest.mark.parametrize(
    "change",
    [{"threshold": 200.0}, {"group": "o_cust"}, {"ascending": False}],
    ids=["filter", "group", "sort"],
)
def test_datafusion_dataframe_fingerprint_follows_the_physical_plan(change):
    from benchbox.core.dataframe.profiling import capture_datafusion_plan
    from benchbox.core.query_plans.parsers.datafusion import DataFusionQueryPlanParser

    build = _datafusion_frames()

    def fingerprint(**kwargs):
        text = capture_datafusion_plan(build(**kwargs)).plan_text
        return DataFusionQueryPlanParser().parse_explain_output("q", text).plan_fingerprint

    assert fingerprint() == fingerprint()
    assert fingerprint(**change) != fingerprint()


@pytest.mark.parametrize(
    ("change", "printed"),
    [({"how": "left"}, "join_type=Right"), ({"limit": 6}, "fetch=6")],
    ids=["join", "limit"],
)
def test_datafusion_dataframe_capture_keeps_printed_join_and_limit(change, printed):
    from benchbox.core.dataframe.profiling import capture_datafusion_plan

    assert printed in capture_datafusion_plan(_datafusion_frames()(**change)).plan_text
