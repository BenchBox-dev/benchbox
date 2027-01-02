import json
from pathlib import Path

import pytest

from benchbox.cli.commands.compare import (
    _append_html_plan_section,
    _compare_plans,
    _format_markdown_comparison,
    _format_plan_analysis_section,
)
from benchbox.cli.commands.compare_plans import _output_summary_html, _output_summary_text
from benchbox.core.query_plans.comparison import compare_query_plans, generate_plan_comparison_summary
from benchbox.core.query_plans.parsers.databend import DatabendQueryPlanParser
from benchbox.core.query_plans.parsers.datafusion import DataFusionQueryPlanParser
from benchbox.core.query_plans.parsers.duckdb import DuckDBQueryPlanParser, extract_explain_json
from benchbox.core.query_plans.parsers.postgresql import PostgreSQLQueryPlanParser
from benchbox.core.query_plans.parsers.presto_trino import PrestoTrinoQueryPlanParser
from benchbox.core.query_plans.parsers.text import strip_literal_directories
from benchbox.core.results.models import BenchmarkResults
from benchbox.core.results.query_plan_models import (
    FINGERPRINT_VERSION,
    JoinType,
    LogicalOperator,
    LogicalOperatorType,
    QueryPlanDAG,
)

pytestmark = [pytest.mark.unit, pytest.mark.medium]

_FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "query_plans"


def _load(name: str) -> str:
    return (_FIXTURES / name).read_text(encoding="utf-8")


def _collect(op: LogicalOperator) -> list[LogicalOperator]:
    return [op, *(node for child in op.children for node in _collect(child))]


def _parse(parser, text: str) -> QueryPlanDAG:
    plan = parser.parse_explain_output("q1", text)
    assert plan is not None
    return plan


def _of_type(plan: QueryPlanDAG, operator_type: LogicalOperatorType) -> list[LogicalOperator]:
    return [n for n in _collect(plan.logical_root) if n.operator_type == operator_type]


class TestTrinoDistributedPlans:
    def test_remote_merge_fragments_are_expanded(self):
        plan = _parse(PrestoTrinoQueryPlanParser(), _load("trino_distributed_orderby_sample.json"))

        assert sorted(n.table_name for n in _of_type(plan, LogicalOperatorType.SCAN)) == ["lineitem", "orders"]

    def test_join_type_ignores_column_names(self):
        plan = _parse(PrestoTrinoQueryPlanParser(), _load("trino_distributed_orderby_sample.json"))

        assert [n.join_type for n in _of_type(plan, LogicalOperatorType.JOIN)] == [JoinType.INNER]

    def test_unexpanded_fragment_reference_is_a_parse_failure(self):
        fragments = json.loads(_load("trino_distributed_orderby_sample.json"))
        del fragments["3"]

        assert PrestoTrinoQueryPlanParser().parse_explain_output("q1", json.dumps(fragments)) is None

    @pytest.mark.parametrize(
        ("old", "new"),
        [
            ("sum(l_extendedprice)", "max(l_extendedprice)"),
            ("(l_quantity < double '24.0')", "(l_quantity < double '25.0')"),
            ('"InnerJoin"', '"LeftJoin"'),
            ('"distribution": "PARTITIONED"', '"distribution": "PARTITIONED", "filter": "(a < b)"'),
        ],
    )
    def test_changed_aggregate_filter_or_join_type_changes_fingerprint(self, old, new):
        text = _load("trino_distributed_orderby_sample.json")
        parser = PrestoTrinoQueryPlanParser()
        base = _parse(parser, text).plan_fingerprint

        assert _parse(parser, text).plan_fingerprint == base
        assert _parse(parser, text.replace(old, new)).plan_fingerprint != base


class TestDataFusionPlans:
    def test_join_on_quantity_column_is_inner_and_keeps_aggregates(self):
        plan = _parse(DataFusionQueryPlanParser(), _load("datafusion_collectleft_inner_quantity.txt"))

        assert [n.join_type for n in _of_type(plan, LogicalOperatorType.JOIN)] == [JoinType.INNER]
        aggregates = _of_type(plan, LogicalOperatorType.AGGREGATE)
        assert [a.aggregation_functions for a in aggregates] == [["sum(lineitem.l_quantity)"]] * 2

    def test_left_semi_join_is_semi(self):
        plan = _parse(DataFusionQueryPlanParser(), _load("datafusion_collectleft_leftsemi.txt"))

        assert [n.join_type for n in _of_type(plan, LogicalOperatorType.JOIN)] == [JoinType.SEMI]

    @pytest.mark.parametrize(
        ("old", "new"),
        [
            ("sum(lineitem.l_quantity)", "max(lineitem.l_quantity)"),
            ("l_quantity@1 < 10.00", "l_quantity@1 < 11.00"),
            ("join_type=Inner", "join_type=Left"),
        ],
    )
    def test_changed_aggregate_filter_or_join_type_changes_fingerprint(self, old, new):
        text = _load("datafusion_collectleft_inner_quantity.txt")
        parser = DataFusionQueryPlanParser()
        base = _parse(parser, text).plan_fingerprint

        assert _parse(parser, text).plan_fingerprint == base
        assert _parse(parser, text.replace(old, new)).plan_fingerprint != base


class TestDuckDBScans:
    def test_pushed_down_filters_and_projections_are_stored(self):
        plan = _parse(DuckDBQueryPlanParser(), _load("duckdb_pushdown_filter.json"))

        (scan,) = _of_type(plan, LogicalOperatorType.SCAN)
        assert scan.table_name == "lineitem"
        assert "(l_quantity < 24.00)" in scan.filter_expressions
        assert scan.projection_expressions == ["l_discount", "l_extendedprice"]

    def test_changed_pushed_down_filter_is_reported(self):
        text = _load("duckdb_pushdown_filter.json")
        parser = DuckDBQueryPlanParser()
        base = _parse(parser, text)
        other = _parse(parser, text.replace("24.00", "25.00"))

        assert _parse(parser, text).plan_fingerprint == base.plan_fingerprint
        comparison = compare_query_plans(base, other)
        assert comparison.similarity.property_mismatches == 1
        assert any("filter_expressions" in d.differences for d in comparison.operator_diffs)

    def test_same_query_at_another_scale_schema_matches(self):
        text = _load("duckdb_pushdown_filter.json")
        parser = DuckDBQueryPlanParser()

        assert (
            _parse(parser, text.replace("memory.main.", "tpch_sf1.main.")).plan_fingerprint
            == _parse(parser, text).plan_fingerprint
        )


def _trino_top_n(name: str, **fields: object) -> str:
    scan = {"name": "TableScan", "descriptor": {"table": "memory:default.orders"}, "children": []}
    return json.dumps({"name": name, **fields, "children": [scan]})


@pytest.mark.parametrize(
    ("name", "key", "base", "changed"),
    [
        ("TopN", "descriptor", {"count": "10", "orderBy": "[total DESC NULLS LAST]"}, {"count": "11"}),
        ("TopN", "descriptor", {"count": "10", "orderBy": "[total DESC NULLS LAST]"}, {"orderBy": "[total ASC]"}),
        ("Sort", "descriptor", {"orderBy": "[total ASC_NULLS_LAST]"}, {"orderBy": "[total DESC_NULLS_LAST]"}),
        ("Sort", "descriptor", {"orderBy": "[total ASC_NULLS_LAST]"}, {"orderBy": "[total ASC_NULLS_FIRST]"}),
        ("TopN", "descriptor", {"count": "10", "orderBy": "[a DESC NULLS LAST]"}, {"orderBy": "[a DESC NULLS FIRST]"}),
        ("Limit", "descriptor", {"count": "5"}, {"count": "6"}),
        ("DistinctLimit", "descriptor", {"limit": "5"}, {"limit": "6"}),
        ("TopN", "identifier", "[10 by (total DESC_NULLS_LAST)]", "[11 by (total DESC_NULLS_LAST)]"),
        ("DistinctLimit", "identifier", "[10][$hashvalue]", "[11][$hashvalue]"),
    ],
)
def test_trino_and_presto_limit_and_sort_keys_change_the_fingerprint(name, key, base, changed):
    parser = PrestoTrinoQueryPlanParser()
    other = {**base, **changed} if isinstance(base, dict) else changed
    first = _parse(parser, _trino_top_n(name, **{key: base})).plan_fingerprint

    assert _parse(parser, _trino_top_n(name, **{key: base})).plan_fingerprint == first
    assert _parse(parser, _trino_top_n(name, **{key: other})).plan_fingerprint != first


def test_commas_inside_sort_expressions_do_not_split_the_key():
    datafusion = _parse(
        DataFusionQueryPlanParser(),
        "physical_plan | SortExec: expr=[substr(t.s,Int64(1),Int64(2))@1 DESC, a[1]@0 ASC NULLS LAST], preserve_partitioning=[false]",
    )
    trino = _parse(
        PrestoTrinoQueryPlanParser(), _trino_top_n("Sort", descriptor={"orderBy": "[substr(s, 1, 2) DESC, a ASC]"})
    )

    assert datafusion.logical_root.sort_keys == [
        {"expr": "substr(t.s,Int64(1),Int64(2))@1", "direction": "DESC"},
        {"expr": "a[1]@0 NULLS LAST", "direction": "ASC"},
    ]
    (trino_sort,) = _of_type(trino, LogicalOperatorType.SORT)
    assert trino_sort.sort_keys == [{"expr": "substr(s, 1, 2)", "direction": "DESC"}, {"expr": "a", "direction": "ASC"}]


def test_datafusion_window_projection_is_not_cut_at_its_first_bracket():
    expression = "a@0 as a, row_number() PARTITION BY [t.a] ORDER BY [t.b DESC NULLS FIRST]@2 as r"
    plan = _parse(DataFusionQueryPlanParser(), f"physical_plan | ProjectionExec: expr=[{expression}]")

    assert plan.logical_root.projection_expressions == [expression]


@pytest.mark.parametrize("reader", ["read_parquet", "read_csv"])
def test_duckdb_file_function_scans_keep_their_filters(reader, tmp_path):
    duckdb = pytest.importorskip("duckdb")
    path = tmp_path / f"t.{reader.removeprefix('read_')}"
    with duckdb.connect() as connection:
        connection.execute(f"copy (select range as a, range as b from range(100)) to '{path}'")
        planner = _duckdb_planner(connection)
        first = planner(f"select a from {reader}('{path}') where b < 5")
        other = planner(f"select a from {reader}('{path}') where b < 6")

    assert len(_of_type(first, LogicalOperatorType.SCAN)) == 1
    assert first.plan_fingerprint != other.plan_fingerprint


def test_presto_join_keeps_every_equality():
    text = json.dumps({"name": "InnerJoin", "identifier": '[("a" = "b") AND ("c" = "d")][$hashvalue]', "children": []})
    parser = PrestoTrinoQueryPlanParser()

    (join,) = _of_type(_parse(parser, text), LogicalOperatorType.JOIN)

    assert '"c" = "d"' in join.join_conditions[0]


def _join_plan(condition: str) -> QueryPlanDAG:
    root = LogicalOperator(
        operator_type=LogicalOperatorType.JOIN,
        operator_id="join_1",
        join_type=JoinType.INNER,
        join_conditions=[condition],
    )
    return QueryPlanDAG(query_id="q1", platform="duckdb", logical_root=root)


def test_changed_join_condition_is_not_fully_similar():
    comparison = compare_query_plans(_join_plan("a = b"), _join_plan("a = c"))

    assert comparison.similarity.overall_similarity < 1.0
    assert comparison.operator_diffs[0].differences["join_conditions"] == {
        "left_only": ["a = b"],
        "right_only": ["a = c"],
    }


def _older_and_current() -> tuple[QueryPlanDAG, QueryPlanDAG]:
    stored = _join_plan("a = b").to_dict()
    stored["fingerprint_version"] = FINGERPRINT_VERSION - 1
    return QueryPlanDAG.from_dict(stored), _join_plan("a = c")


def _results(plan: QueryPlanDAG, milliseconds: float) -> BenchmarkResults:
    results = BenchmarkResults.__new__(BenchmarkResults)
    results.run_id = "run"
    results.query_results = [{"query_id": "q1", "execution_time_ms": milliseconds, "query_plan": plan}]
    return results


@pytest.mark.parametrize("embedded", ["duckdb", "citus"])
def test_unparsed_nested_plan_is_not_an_identical_plan(embedded, capsys):
    def captured(table):
        child = {"Node Type": "Seq Scan", "Relation Name": table}
        scan = {"Node Type": "Custom Scan"}
        if embedded == "duckdb":
            scan["DuckDB Execution Plan"] = child
        else:
            scan["Distributed Query"] = {"Job": {"Tasks": [{"Remote Plan": child}]}}
        raw = json.dumps([{"Plan": {"Node Type": "Limit", "Plans": [scan]}}])
        saved = _parse(PostgreSQLQueryPlanParser(), raw).to_dict()
        saved.pop("raw_explain_output")
        return QueryPlanDAG.from_dict(saved)

    left, right = captured("orders"), captured("lineitem")
    comparison = compare_query_plans(left, right)
    assert not comparison.comparable and not comparison.plans_identical and not comparison.fingerprints_match
    report = _compare_plans(_results(left, 10), _results(right, 100), 0.0)
    assert (report["plans_not_comparable"], report["plans_compared"], report["regressions"]) == (1, 0, [])
    assert "nested execution" in capsys.readouterr().err


@pytest.mark.parametrize(
    "embedded",
    [
        "unstructured plan",
        [],
        [{"name": "MOONCAKE_SCAN", "extra_info": {"Filters": "v > 1"}}],
        [{"name": "SEQ_SCAN", "extra_info": {"Table": "a"}}, {"name": "SEQ_SCAN", "extra_info": {"Table": "b"}}],
        {
            "name": "HASH_JOIN",
            "extra_info": {"Conditions": "k = k"},
            "children": [{"name": "SEQ_SCAN", "extra_info": {"Table": table}} for table in ("a", "b")],
        },
    ],
)
def test_incomplete_duckdbscan_cannot_establish_equality(embedded):
    scan = {"Node Type": "Custom Scan", "Custom Plan Provider": "DuckDBScan", "DuckDB Execution Plan": embedded}
    plan = _parse(PostgreSQLQueryPlanParser(), json.dumps([{"Plan": scan}]))
    if plan.logical_root.children:
        assert not plan.logical_root.children[0].join_type
    assert not compare_query_plans(plan, plan).comparable


@pytest.mark.parametrize(
    "extra_info",
    [
        "items",
        "items\n[INFOSEPARATOR]\nFilters: v>1",
        json.dumps({"Table": "items", "Filters": "v>1"}),
        {"Table": "items", "Filters": {"v": ">1"}},
        {"Table": "items", "Projections": 1},
        {"Table": "items", "Filters": ["v>1", {"column": "k"}]},
        {"Table": "items", "Projections": ["v", None]},
        {"Table": "items", "Expression": "v>1"},
        {"Table": "items", "Dynamic Filters": "v>1"},
        json.dumps({"Table": "items"}),
    ],
)
def test_embedded_scan_with_unread_details_keeps_its_table_but_is_incomparable(extra_info):
    nested = [{"name": "SEQ_SCAN", "extra_info": extra_info}]
    wrapper = {"Node Type": "Custom Scan", "Custom Plan Provider": "DuckDBScan", "DuckDB Execution Plan": nested}
    plan = _parse(PostgreSQLQueryPlanParser(), json.dumps([{"Plan": wrapper}]))
    (scan,) = plan.logical_root.children
    assert scan.table_name == "items"
    assert not compare_query_plans(plan, plan).comparable


@pytest.mark.parametrize("name", ["SEQ_SCAN", "MOONCAKE_SCAN "])
@pytest.mark.parametrize("details", [{}, {"Filters": "v>1", "Projections": ["v", "k"]}])
def test_embedded_scan_with_structured_details_is_comparable(name, details):
    nested = [{"name": name, "extra_info": {"Table": "items", **details}}]
    wrapper = {"Node Type": "Custom Scan", "Custom Plan Provider": "DuckDBScan", "DuckDB Execution Plan": nested}
    plan = _parse(PostgreSQLQueryPlanParser(), json.dumps([{"Plan": wrapper}]))
    (scan,) = plan.logical_root.children
    assert scan.table_name == "items"
    assert compare_query_plans(plan, plan).plans_identical


@pytest.mark.parametrize(
    ("name", "fields"),
    [
        ("HASH_JOIN", {"Join Type": "INNER"}),
        ("FILTER", {"Expression": []}),
        ("FILTER", {"Estimated Cardinality": "2"}),
        ("UNGROUPED_AGGREGATE", {"Aggregates": []}),
        ("ORDER_BY", {"Order By": []}),
        ("TOP_N", {"Order By": "k DESC"}),
        ("TOP_N", {"Order By": "k DESC", "Top": False}),
        ("TOP_N", {"Top": 10}),
    ],
)
def test_missing_embedded_fields_cannot_be_filled_from_unrelated_metadata(name, fields):
    tables = ("a", "b") if name == "HASH_JOIN" else ("a",)
    children = [{"name": "SEQ_SCAN", "extra_info": {"Table": table}} for table in tables]
    nested = {"name": name, "extra_info": fields, "children": children}
    wrapper = {"Node Type": "Custom Scan", "Custom Plan Provider": "DuckDBScan", "DuckDB Execution Plan": [nested]}
    plan = _parse(PostgreSQLQueryPlanParser(), json.dumps([{"Plan": wrapper}]))
    assert not compare_query_plans(plan, plan).comparable
    (operator,) = plan.logical_root.children
    assert not (operator.join_conditions or operator.filter_expressions or operator.aggregation_functions)


@pytest.mark.parametrize(
    ("name", "fields"),
    [
        ("HASH_JOIN", {"Join Type": "INNER", "Conditions": ["k = v", None]}),
        ("FILTER", {"Expression": ["k > 1", {}]}),
        ("HASH_GROUP_BY", {"Aggregates": ["sum(k)"], "Groups": 1}),
        ("HASH_GROUP_BY", {"Aggregates": ["sum(k)", {}], "Groups": ["v"]}),
        ("ORDER_BY", {"Order By": ["k ASC", None]}),
        ("TOP_N", {"Order By": "k DESC", "Top": 1, "Offset": True}),
        ("PROJECTION", {"Projections": ["k", 1]}),
        ("PROJECTION", {"Projections": ["k"], "Filters": "v>0"}),
        ("HASH_JOIN", {"Join Type": "INNER", "Conditions": "k = v", "Residual": "w>0"}),
        ("TOP_N", {"Order By": "k DESC", "Top": 10, "Limit": 1}),
        ("HASH_GROUP_BY", {"Aggregates": "sum(k)", "Groups": "k", "Grouping Sets": ["k", "v"]}),
    ],
)
def test_partly_decoded_embedded_fields_cannot_establish_equality(name, fields):
    tables = ("a", "b") if name == "HASH_JOIN" else ("a",)
    children = [{"name": "SEQ_SCAN", "extra_info": {"Table": table}} for table in tables]
    nested = {"name": name, "extra_info": fields, "children": children}
    wrapper = {"Node Type": "Custom Scan", "Custom Plan Provider": "DuckDBScan", "DuckDB Execution Plan": [nested]}
    plan = _parse(PostgreSQLQueryPlanParser(), json.dumps([{"Plan": wrapper}]))
    assert plan.logical_root.children[0].children[0].table_name == "a"
    assert not compare_query_plans(plan, plan).comparable


@pytest.mark.parametrize("children", [None, [None], [{}], "truncated"])
def test_invalid_embedded_child_does_not_erase_the_native_plan(children):
    nested = {"name": "FILTER", "extra_info": {"Expression": "k > 1"}, "children": children}
    wrapper = {"Node Type": "Custom Scan", "Custom Plan Provider": "DuckDBScan", "DuckDB Execution Plan": [nested]}
    native = {"Node Type": "Append", "Plans": [wrapper, {"Node Type": "Seq Scan", "Relation Name": "survives"}]}
    plan = _parse(PostgreSQLQueryPlanParser(), json.dumps([{"Plan": native}]))
    assert plan.logical_root.children[1].table_name == "survives"
    assert not compare_query_plans(plan, plan).comparable


def test_embedded_root_variants_preserve_grouping_and_qualified_tables():
    def capture(table, typed):
        scan = {"operator_type": "SEQ_SCAN", "extra_info": {"Table": table}}
        agg = {"type": "HASH_GROUP_BY", "extra_info": {"Groups": "key", "Aggregates": "sum(v)"}, "children": [scan]}
        if typed:
            explain = {"type": "EXPLAIN_ANALYZE", "children": [agg]}
            nested = {"operator": [{"type": "RESULT_COLLECTOR", "children": [explain]}]}
        else:
            nested = {"children": [{"name": "QUERY_PLAN", "children": [agg]}]}
        wrapper = {"Node Type": "Custom Scan", "Custom Plan Provider": "DuckDBScan", "DuckDB Execution Plan": nested}
        return _parse(PostgreSQLQueryPlanParser(), json.dumps([{"Plan": wrapper}]))

    first = capture("north.items", True)
    assert compare_query_plans(first, capture("north.items", False)).plans_identical
    assert first.plan_fingerprint != capture("south.items", True).plan_fingerprint
    assert not compare_query_plans(capture(None, False), first).comparable


@pytest.mark.parametrize("invalid", [{"Plans": [None]}, {"Plans": None}, {"Node Type": "Sort", "Sort Key": [42]}])
def test_invalid_citus_worker_does_not_erase_native_or_sibling_scans(invalid):
    remote = [[{"Plan": invalid}, {"Plan": {"Node Type": "Seq Scan", "Relation Name": "shard_2"}}]]
    job = {"Task Count": 2, "Tasks": [{"Remote Plan": remote}]}
    citus = {
        "Node Type": "Custom Scan",
        "Custom Plan Provider": "Citus Adaptive",
        "Distributed Query": {"Job": job},
    }
    native = {"Node Type": "Append", "Plans": [citus, {"Node Type": "Seq Scan", "Relation Name": "local"}]}
    plan = _parse(PostgreSQLQueryPlanParser(), json.dumps([{"Plan": native}]))
    distributed, local = plan.logical_root.children
    assert local.table_name == "local"
    assert distributed.children[0].table_name == "shard_2"
    assert not compare_query_plans(plan, plan).comparable


def test_partial_citus_job_preserves_visible_tasks_but_cannot_establish_equality():
    subplan = {"Plan": {"Node Type": "Result", "Output": ["k"]}}
    worker = {"Plan": {"Node Type": "Seq Scan", "Relation Name": "lineitem_360000", "Filter": "k > 1"}}
    task = {"Node": "host=private-host dbname=private-database", "Remote Plan": [[worker]]}
    job = {"Task Count": 2, "Tasks Shown": "One of 2", "Tasks": [task]}
    partial = {"Node Type": "Custom Scan", "Custom Plan Provider": "Citus Adaptive"}
    partial["Distributed Query"] = {"Subplans": None, "Job": job}
    partial_plan = _parse(PostgreSQLQueryPlanParser(), json.dumps([{"Plan": partial}]))
    assert partial_plan.logical_root.children[0].table_name == "lineitem_360000"
    assert not compare_query_plans(partial_plan, partial_plan).comparable
    custom = {
        "Node Type": "Custom Scan",
        "Custom Plan Provider": "Citus Adaptive",
        "Distributed Query": {"Subplans": [{"PlannedStmt": [subplan]}], "Job": job},
    }
    plan = _parse(PostgreSQLQueryPlanParser(), json.dumps([{"Plan": custom}]))
    saved = plan.to_dict()
    saved.pop("raw_explain_output")
    assert "private-" not in json.dumps(saved)
    restored = QueryPlanDAG.from_dict(saved)
    root = restored.logical_root
    assert root.physical_operator.properties["task_count"] == 2
    assert root.physical_operator.properties["tasks_shown"] == 1
    projected, scan = root.children
    assert projected.projection_expressions == ["k"]
    assert scan.table_name == "lineitem_360000"
    assert scan.filter_expressions == ["k > 1"]
    assert not compare_query_plans(restored, restored).comparable


def test_nested_duckdbscans_share_one_operator_id_space():
    scans = [
        {
            "Node Type": "Custom Scan",
            "Custom Plan Provider": "DuckDBScan",
            "DuckDB Execution Plan": [{"name": "SEQ_SCAN", "extra_info": {"Table": table}}],
        }
        for table in ("a", "b")
    ]
    plan = _parse(PostgreSQLQueryPlanParser(), json.dumps([{"Plan": {"Node Type": "Append", "Plans": scans}}]))
    nodes = _collect(plan.logical_root)
    assert [node.table_name for node in nodes if node.table_name] == ["a", "b"]
    assert len({node.operator_id for node in nodes}) == len(nodes)


def test_legacy_custom_scan_is_unknown_but_visible_native_children_remain_comparable():
    raw = json.dumps([{"Plan": {"Node Type": "Custom Scan", "Plans": [{"Node Type": "Seq Scan"}]}}])
    plan = _parse(PostgreSQLQueryPlanParser(), raw)
    legacy = plan.to_dict()
    legacy["logical_root"]["physical_operator"]["properties"] = {}
    assert not compare_query_plans(QueryPlanDAG.from_dict(legacy), plan).comparable
    assert compare_query_plans(plan, plan).plans_identical


def test_duckdb_runtime_observations_are_not_optimizer_estimates():
    node = {"operator_name": "TABLE_SCAN", "operator_timing": 0.001, "operator_cardinality": 10}
    raw = json.dumps({"latency": 0.01, "rows_returned": 10, "children": [node]})
    plan = _parse(DuckDBQueryPlanParser(), raw)
    assert plan.estimated_cost is None and plan.estimated_rows is None
    assert plan.logical_root.physical_operator.properties["cardinality"] == 10


def test_plans_from_different_fingerprint_versions_are_not_comparable():
    older, current = _older_and_current()

    comparison = compare_query_plans(older, current)

    assert comparison.comparable is False
    assert comparison.operator_diffs == []
    assert "not comparable" in comparison.summary


def test_compare_cli_counts_older_plans_as_not_comparable_and_not_regressed(capsys):
    older, current = _older_and_current()

    report = _compare_plans(_results(older, 10.0), _results(current, 100.0), 0.0)

    assert (report["plans_not_comparable"], report["plans_compared"], report["regressions"]) == (1, 0, [])
    assert "cannot be compared" in capsys.readouterr().err


@pytest.mark.parametrize("output_format", ["text", "html"])
def test_compare_reports_do_not_pass_plan_regressions_they_could_not_check(output_format):
    older, current = _older_and_current()
    comparison = {"plan_comparison": _compare_plans(_results(older, 10.0), _results(current, 100.0), 0.0)}
    lines: list[str] = []
    if output_format == "text":
        _format_plan_analysis_section(lines, comparison)
    else:
        _append_html_plan_section(lines, comparison)
    report = "\n".join(lines)

    assert "No plan-correlated regressions detected" not in report
    assert "not checked for 1" in report
    if output_format == "html":
        assert (
            "background: #d4edda; padding: 15px; border-radius: 8px; text-align: center;'><strong>0</strong><br>Regressions"
            not in report
        )


@pytest.mark.parametrize("render", [_output_summary_text, _output_summary_html])
def test_plan_summary_does_not_pass_regressions_it_could_not_check(render, capsys):
    older, current = _older_and_current()
    summary = generate_plan_comparison_summary(_results(older, 10.0), _results(current, 100.0))

    report = render(summary) or capsys.readouterr().out

    assert "No regressions detected" not in report
    assert "not checked for 1" in report


@pytest.mark.parametrize(("join_type", "expected"), [("Semi", JoinType.SEMI), ("Anti", JoinType.ANTI)])
def test_datafusion_join_side_changes_the_fingerprint_but_not_the_type_or_conditions(join_type, expected):
    text = _load("datafusion_collectleft_leftsemi.txt")
    parser = DataFusionQueryPlanParser()

    left = _parse(parser, text.replace("join_type=LeftSemi", f"join_type=Left{join_type}"))
    right = _parse(parser, text.replace("join_type=LeftSemi", f"join_type=Right{join_type}"))

    (left_join,) = _of_type(left, LogicalOperatorType.JOIN)
    (right_join,) = _of_type(right, LogicalOperatorType.JOIN)
    assert (left_join.join_type, right_join.join_type) == (expected, expected)
    assert left_join.join_conditions == right_join.join_conditions == ["(c_custkey@0, o_custkey@0)"]
    assert left.plan_fingerprint != right.plan_fingerprint
    assert compare_query_plans(left, right).similarity.property_mismatches == 1


_LOGICAL_PLAN = "Sort: t.a ASC NULLS LAST, fetch=5\n  Aggregate: groupBy=[[t.a]], aggr=[[sum(t.v)]]\n    TableScan: t projection=[a, v]"


@pytest.mark.parametrize(
    "text", [_LOGICAL_PLAN, "\n".join(f"| {line}" for line in _LOGICAL_PLAN.split("\n"))], ids=["bare", "piped"]
)
def test_datafusion_raw_logical_plan_keeps_tree_group_keys_and_sort_keys(text):
    plan = _parse(DataFusionQueryPlanParser(), text)

    (sort,) = _of_type(plan, LogicalOperatorType.SORT)
    (aggregate,) = sort.children
    assert sort.sort_keys == [{"expr": "t.a NULLS LAST", "direction": "ASC"}]
    assert aggregate.group_by_keys == ["t.a"]
    assert [child.table_name for child in aggregate.children] == ["t"]


def test_datafusion_sort_keys_keep_column_names_containing_a_direction():
    plan = _parse(
        DataFusionQueryPlanParser(),
        "physical_plan | SortExec: expr=[description@0 ASC NULLS LAST, ascii@1 DESC], preserve_partitioning=[false]",
    )

    assert plan.logical_root.sort_keys == [
        {"expr": "description@0 NULLS LAST", "direction": "ASC"},
        {"expr": "ascii@1", "direction": "DESC"},
    ]


def test_markdown_report_says_plan_regressions_were_not_checked():
    older, current = _older_and_current()
    baseline, newer = _results(older, 10.0), _results(current, 100.0)
    baseline.benchmark_name, baseline.platform, baseline.scale_factor = "tpch", "duckdb", 0.01
    comparison = {
        "baseline_file": "a.json",
        "current_file": "b.json",
        "performance_changes": {},
        "query_comparisons": [],
        "plan_comparison": _compare_plans(baseline, newer, 0.0),
    }

    assert "not checked for 1" in _format_markdown_comparison(comparison, baseline, newer, show_all=False)


def test_datafusion_nested_loop_projection_is_not_read_as_join_keys():
    plan = _parse(
        DataFusionQueryPlanParser(),
        "physical_plan | NestedLoopJoinExec: join_type=Inner, filter=a@0 < b@1, projection=[a@0, b@1]",
    )

    assert plan.logical_root.join_conditions == ["a@0 < b@1"]


def test_presto_aggregate_functions_drop_source_positions():
    text = _load("presto_captured_aggregate.json")
    parser = PrestoTrinoQueryPlanParser()
    moved = text.replace("(1:38)", "(4:12)")

    assert moved != text
    assert _parse(parser, moved).plan_fingerprint == _parse(parser, text).plan_fingerprint


def test_slower_run_with_older_plans_is_neither_changed_nor_regressed():
    older, current = _older_and_current()

    summary = generate_plan_comparison_summary(_results(older, 10.0), _results(current, 100.0))

    assert (summary.plans_not_comparable, summary.plans_compared, summary.plans_changed) == (1, 0, 0)
    assert summary.performance_correlations == []
    assert [d.change_type for d in summary.structural_differences] == ["not_comparable"]


_BASE_SQL = (
    "select a.k, a.g, sum(a.v) as total from a join b on a.k = b.k where a.v < 10 "
    "group by a.k, a.g order by a.k asc limit 5"
)

_VARIANTS = {
    "filter": [("a.v < 10", "a.v < 11")],
    "join_type": [("from a join b", "from a left join b")],
    "aggregate": [("sum(a.v)", "max(a.v)")],
    "group_key": [("a.k, a.g, sum", "a.k, a.h, sum"), ("group by a.k, a.g", "group by a.k, a.h")],
    "sort_direction": [("order by a.k asc", "order by a.k desc")],
    "limit": [("limit 5", "limit 6")],
    "offset": [("limit 5", "limit 5 offset 2")],
}

_TABLES = (
    "create table a as select range as k, range % 3 as g, range % 4 as h, range % 20 as v from range(1000)",
    "create table b as select range * 2 as k from range(800)",
)


def _duckdb_planner(connection):
    def plan(sql: str) -> QueryPlanDAG:
        rows = connection.execute(f"EXPLAIN (FORMAT JSON) {sql}").fetchall()
        return _parse(DuckDBQueryPlanParser(), extract_explain_json(rows))

    return plan


def _datafusion_planner(connection, directory: Path | None):
    datafusion = pytest.importorskip("datafusion")
    context = datafusion.SessionContext()
    for name in ("a", "b"):
        if directory is None:
            table = connection.sql(f"select * from {name}").to_arrow_table()
            context.register_record_batches(name, [table.to_batches()])
        else:
            path = directory / f"{name}.parquet"
            connection.execute(f"copy {name} to '{path}' (format parquet)")
            context.register_parquet(name, str(path))

    def plan(sql: str) -> QueryPlanDAG:
        lines = []
        for batch in context.sql(f"EXPLAIN {sql}").collect():
            for kind, text in zip(batch.column(0).to_pylist(), batch.column(1).to_pylist(), strict=True):
                first, *rest = text.split("\n")
                lines.append(f"{kind} | {first}")
                lines.extend(f"{' ' * len(kind)} | {line}" for line in rest)
        return _parse(DataFusionQueryPlanParser(), "\n".join(lines))

    return plan


@pytest.fixture(scope="module", params=["duckdb", "datafusion-memory", "datafusion-parquet"])
def planner(request, tmp_path_factory):
    duckdb = pytest.importorskip("duckdb")
    connection = duckdb.connect()
    for statement in _TABLES:
        connection.execute(statement)

    if request.param == "duckdb":
        yield _duckdb_planner(connection)
    else:
        directory = tmp_path_factory.mktemp("plans") if request.param == "datafusion-parquet" else None
        yield _datafusion_planner(connection, directory)
    connection.close()


def _variant(name: str) -> str:
    sql = _BASE_SQL
    for old, new in _VARIANTS[name]:
        sql = sql.replace(old, new)
    return sql


@pytest.mark.parametrize("change", list(_VARIANTS))
def test_each_query_change_changes_the_fingerprint(planner, change):
    base = planner(_BASE_SQL)

    assert planner(_BASE_SQL).plan_fingerprint == base.plan_fingerprint
    assert planner(_variant(change)).plan_fingerprint != base.plan_fingerprint


def test_sort_direction_survives_literal_normalization(planner):
    base = planner(_BASE_SQL).normalized_fingerprint

    assert planner(_variant("sort_direction")).normalized_fingerprint != base
    assert planner(_variant("filter")).normalized_fingerprint == base


@pytest.mark.parametrize("planner", ["datafusion-parquet"], indirect=True)
def test_datafusion_names_scans_that_print_a_source(planner):
    scans = _of_type(planner(_BASE_SQL), LogicalOperatorType.SCAN)

    assert sorted(n.table_name for n in scans) == ["a", "b"]


@pytest.mark.parametrize(
    ("native", "expected"),
    [
        ("LEFT SEMI", JoinType.SEMI),
        ("LEFT ANTI JOIN", JoinType.ANTI),
        ("RIGHT MARK", JoinType.MARK),
        ("LEFT OUTER JOIN", JoinType.LEFT),
        ("ASOF", None),
    ],
)
def test_join_type_harmonization(native, expected):
    assert DatabendQueryPlanParser()._harmonize_join_type(native) == expected


def _partitioned_data(root: Path) -> Path:
    duckdb = pytest.importorskip("duckdb")
    (root / "part").mkdir(parents=True)
    connection = duckdb.connect()
    connection.execute(
        f"COPY (SELECT range AS x, 2020 + range % 2 AS y FROM range(100)) TO '{root}/part' "
        "(FORMAT parquet, PARTITION_BY (y), OVERWRITE_OR_IGNORE)"
    )
    connection.execute(f"COPY (SELECT range AS c_id, 'n' || range AS c_name FROM range(3)) TO '{root}/c.parquet'")
    connection.close()
    return root


def _datafusion_plans(root: Path):
    datafusion = pytest.importorskip("datafusion")
    context = datafusion.SessionContext()
    context.register_parquet("c", str(root / "c.parquet"))
    context.sql(f"CREATE EXTERNAL TABLE part STORED AS parquet PARTITIONED BY (y) LOCATION '{root}/part/'").collect()

    def plan(sql: str) -> QueryPlanDAG:
        batches = context.sql(f"EXPLAIN {sql}").collect()
        text = "\n".join(
            f"{kind.as_py()}\n{body.as_py()}" for batch in batches for kind, body in zip(batch[0], batch[1])
        )
        return _parse(DataFusionQueryPlanParser(), text)

    return plan


def _duckdb_plans(root: Path):
    duckdb = pytest.importorskip("duckdb")
    connection = duckdb.connect()
    connection.execute("CREATE TABLE o AS SELECT range AS o_id FROM range(30)")
    connection.execute(
        f"CREATE VIEW part AS SELECT * FROM read_parquet('{root}/part/*/*.parquet', "
        "hive_partitioning=true, filename=true)"
    )

    def plan(sql: str) -> QueryPlanDAG:
        return _parse(DuckDBQueryPlanParser(), extract_explain_json(connection.execute(_explain(sql)).fetchall()))

    def _explain(sql: str) -> str:
        return f"EXPLAIN (FORMAT JSON) {sql.replace('{root}', str(root))}"

    return plan


_SELF_JOIN = "SELECT {} FROM c a JOIN c b ON a.c_id = b.c_id + 1"
_RECURSIVE = "WITH RECURSIVE r(n) AS (SELECT 1 {} SELECT n + 1 FROM r WHERE n < 5) SELECT * FROM r"


@pytest.fixture(scope="module")
def two_locations(tmp_path_factory):
    return [_partitioned_data(tmp_path_factory.mktemp(name) / "data") for name in ("here", "moved")]


def test_datafusion_printed_details_are_compared(two_locations):
    plan, moved = (_datafusion_plans(root) for root in two_locations)
    pairs = [
        (_SELF_JOIN.format("a.c_name x, b.c_name y"), _SELF_JOIN.format("b.c_name x, a.c_name y")),
        (_SELF_JOIN.format("a.c_name"), _SELF_JOIN.format("b.c_name")),
        ("SELECT a.c_id, b.c_name FROM c a JOIN c b ON a.c_id = b.c_id", _SELF_JOIN.format("a.c_id, b.c_name")),
        ("SELECT * FROM part WHERE y = 2020", "SELECT * FROM part WHERE y = 2021"),
        ("SELECT count(*) FROM part WHERE y = 2020", "SELECT count(*) FROM part WHERE y = 2021"),
        (_RECURSIVE.format("UNION ALL"), _RECURSIVE.format("UNION")),
        ("SELECT * FROM generate_series(1, 10)", "SELECT * FROM generate_series(1, 20)"),
        ("SELECT * FROM generate_series(1, 10)", "SELECT * FROM range(1, 10)"),
        ("SELECT * FROM (VALUES (1), (2)) v(a)", "SELECT * FROM (VALUES (1), (3)) v(a)"),
    ]

    for base, changed in pairs:
        fingerprint = plan(base).plan_fingerprint
        assert plan(changed).plan_fingerprint != fingerprint, changed
        assert plan(base).plan_fingerprint == fingerprint, base
        assert moved(base).plan_fingerprint == fingerprint, base
    assert [n.table_name for n in _of_type(plan("SELECT * FROM part"), LogicalOperatorType.SCAN)] == ["part"]


def test_datafusion_physical_only_partition_paths_keep_the_partition_not_the_directory_constructed():
    def plan(directory: str, year: int) -> QueryPlanDAG:
        return _parse(
            DataFusionQueryPlanParser(),
            f"DataSourceExec: file_groups={{1 group: [[{directory}/part/y={year}/data_0.parquet]]}}, "
            "projection=[x], file_type=parquet",
        )

    base = plan("private/a", 2020)

    assert base.plan_fingerprint == plan("private/env=b/moved", 2020).plan_fingerprint
    assert base.plan_fingerprint != plan("private/a", 2021).plan_fingerprint
    assert base.logical_root.filter_expressions == ["partition: y='2020'"]


def test_datafusion_physical_only_partition_text_is_masked_like_a_literal_constructed():
    plans = [
        _parse(
            DataFusionQueryPlanParser(),
            f"DataSourceExec: file_groups={{1 group: [[t/region={region}/d.parquet]]}}, projection=[x]",
        )
        for region in ("EU", "US")
    ]

    assert plans[0].plan_fingerprint != plans[1].plan_fingerprint
    assert plans[0].normalized_fingerprint == plans[1].normalized_fingerprint


def test_datafusion_keeps_each_partition_filter_with_its_scan(two_locations):
    plan = _datafusion_plans(two_locations[0])
    query = (
        "SELECT x.x FROM (SELECT * FROM part WHERE y = {}) x LEFT JOIN (SELECT * FROM part WHERE y = {}) z ON x.x = z.x"
    )

    first = plan(query.format(2020, 2021))
    assert plan(query.format(2021, 2020)).plan_fingerprint != first.plan_fingerprint
    assert plan(query.format(2020, 2021)).plan_fingerprint == first.plan_fingerprint


@pytest.mark.parametrize(
    "query",
    ["SELECT * FROM (VALUES ('{}')) v(a)", "SELECT * FROM part WHERE y = '{}'"],
)
def test_datafusion_typed_literals_are_masked(two_locations, query):
    plan = _datafusion_plans(two_locations[0])
    first, second = (plan(query.format(value)) for value in ("2020", "2021"))

    assert first.plan_fingerprint != second.plan_fingerprint
    assert first.normalized_fingerprint == second.normalized_fingerprint


def test_datafusion_url_tables_do_not_store_their_directory(two_locations):
    datafusion = pytest.importorskip("datafusion")
    query = (
        "SELECT sum(a.c_id) FROM '{0}/c.parquet' a JOIN '{0}/part/y=2020/data_0.parquet' b "
        "ON a.c_id = b.x WHERE b.x > 1"
    )
    signatures = []
    for root in two_locations:
        context = datafusion.SessionContext().enable_url_table()
        batches = context.sql(f"EXPLAIN {query.format(root)}").collect()
        text = "\n".join(
            f"{kind.as_py()}\n{body.as_py()}" for batch in batches for kind, body in zip(batch[0], batch[1])
        )
        signatures.append(_parse(DataFusionQueryPlanParser(), text).logical_root.get_structural_signature())

    assert signatures[0] == signatures[1]
    assert str(two_locations[0].parent.name) not in signatures[0]


def test_duckdb_renamed_filename_column_does_not_store_its_directory(two_locations):
    duckdb = pytest.importorskip("duckdb")
    queries = [
        "SELECT x FROM named WHERE src = '{}/part/y=2020/data_0.parquet'",
        "SELECT x FROM named WHERE src = '{}/part/y=2021/data_0.parquet'",
        "SELECT x FROM named WHERE src = '{}/part/y=2020/data_0.parquet' OR x > 90",
    ]
    signatures = []
    for root in two_locations:
        connection = duckdb.connect()
        connection.execute(
            f"CREATE VIEW named AS SELECT * FROM read_parquet('{root}/part/*/*.parquet', filename='src')"
        )
        plans = [
            _parse(
                DuckDBQueryPlanParser(),
                extract_explain_json(connection.execute(f"EXPLAIN (FORMAT JSON) {q.format(root)}").fetchall()),
            )
            for q in queries
        ]
        signatures.append([p.logical_root.get_structural_signature() for p in plans])

    assert signatures[0] == signatures[1]
    assert len(set(signatures[0])) == len(queries)
    assert str(two_locations[0].parent.name) not in "".join(signatures[0])


@pytest.mark.parametrize(
    "literal",
    [
        "C:\\\\secret\\\\y=1\\\\d.parquet",
        "file:///secret/y=1/d.parquet",
        "s3://secret/y=1/d.parquet",
        "gs://secret/y=1/d.parquet",
        "abfss://c@secret/y=1/d.parquet",
        "hf://datasets/secret/y=1/d.parquet",
    ],
)
def test_file_filter_paths_keep_only_partitions_and_file_name_constructed(literal):
    assert strip_literal_directories(f"(src = '{literal}')", any_separator=True) == "(src = 'y=1/d.parquet')"


def test_duckdb_partition_filters_and_percentage_limits_are_compared(two_locations):
    plan, moved = (_duckdb_plans(root) for root in two_locations)
    pairs = [
        ("SELECT x FROM part WHERE y = 2020", "SELECT x FROM part WHERE y = 2021"),
        (
            "SELECT x FROM part WHERE filename = '{root}/part/y=2020/data_0.parquet'",
            "SELECT x FROM part WHERE filename = '{root}/part/y=2021/data_0.parquet'",
        ),
        ("SELECT * FROM o LIMIT 10%", "SELECT * FROM o LIMIT 20%"),
        ("SELECT * FROM o ORDER BY 1 LIMIT 10%", "SELECT * FROM o ORDER BY 1 LIMIT 20%"),
    ]

    for base, changed in pairs:
        first = plan(base)
        assert plan(changed).plan_fingerprint != first.plan_fingerprint, changed
        assert plan(base).plan_fingerprint == first.plan_fingerprint, base
        other = moved(base)
        assert other.plan_fingerprint == first.plan_fingerprint, base
        for node in _collect(other.logical_root):
            assert str(two_locations[1]) not in json.dumps(node.filter_expressions), base


@pytest.mark.parametrize(
    ("name", "details"),
    [
        ("LIMIT_PERCENT", {"Limit": "10.000000%"}),
        ("SEQ_SCAN", {"Table": "t", "File Filters": "(y = 2020)"}),
    ],
)
def test_embedded_duckdb_reads_percentage_limits_and_file_filters_constructed(name, details):
    node = {"name": name, "children": [], "extra_info": details}

    operator = DuckDBQueryPlanParser().parse_embedded_plan(node, PostgreSQLQueryPlanParser())

    assert "incomplete_fields" not in operator.physical_operator.platform_metadata
    assert operator.filter_expressions
