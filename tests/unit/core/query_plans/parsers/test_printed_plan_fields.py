from __future__ import annotations

import json
from pathlib import Path

import pytest

from benchbox.core.query_plans.parsers.cedardb import CedarDBQueryPlanParser
from benchbox.core.query_plans.parsers.doris import DorisQueryPlanParser
from benchbox.core.query_plans.parsers.postgresql import PostgreSQLQueryPlanParser
from benchbox.core.query_plans.parsers.questdb import QuestDBQueryPlanParser
from benchbox.core.query_plans.parsers.registry import get_parser_for_platform
from benchbox.core.query_plans.parsers.singlestore import SingleStoreQueryPlanParser
from benchbox.core.query_plans.parsers.sqlite import SQLiteQueryPlanParser
from benchbox.core.results.query_plan_models import LogicalOperator
from benchbox.platforms.cedardb import CedarDBAdapter
from benchbox.platforms.postgresql import PostgreSQLAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]

TESTS = Path(__file__).parents[4]
ENGINE_OUTPUT = TESTS / "unit" / "query_plans" / "parser_conformance"
RECORDED = TESTS / "fixtures" / "query_plans"


def _nodes(node: LogicalOperator):
    yield node
    for child in node.children:
        yield from _nodes(child)


def _values(plan, field: str) -> list:
    found: list = []
    for node in _nodes(plan.logical_root):
        value = getattr(node, field)
        if value is not None:
            found += value if isinstance(value, list) else [getattr(value, "value", value)]
    return found


def _engine_plan(engine: str, shape: str):
    text = (ENGINE_OUTPUT / engine / f"{shape}.txt").read_text(encoding="utf-8")
    return get_parser_for_platform(engine).parse_explain_output(shape, text)


_CHANGES = [
    ("filter", "filter_changed"),
    ("inner", "left"),
    ("semi", "anti"),
    ("group_two_aggregates", "aggregate_changed"),
    ("group_two_aggregates", "group_key_changed"),
    ("order_by", "order_changed"),
    ("limit", "limit_changed"),
]


@pytest.mark.parametrize(
    ("engine", "before", "after"),
    [
        (engine, before, after)
        for engine in ("cedardb", "postgresql", "questdb")
        for before, after in _CHANGES
        if not (engine == "postgresql" and before == "limit")
    ]
    + [("sqlite", "inner", "left")],
)
def test_changing_the_query_changes_the_fingerprint(engine, before, after):
    assert _engine_plan(engine, before).plan_fingerprint != _engine_plan(engine, after).plan_fingerprint


@pytest.mark.parametrize(
    ("engine", "shape", "field", "expected"),
    [
        ("questdb", "two_column_join", "join_conditions", ["c.c_region=o.o_region and c.c_id=o.o_cust"]),
        ("questdb", "left", "join_type", ["left"]),
        ("questdb", "subquery", "join_type", ["cross"]),
        ("questdb", "aggregate_changed", "group_by_keys", ["o_region"]),
        ("questdb", "aggregate_changed", "aggregation_functions", ["min(o_total)", "count(o_id)"]),
        ("questdb", "anti", "filter_expressions", ["c.c_id=null"]),
        ("questdb", "top_n", "limit_count", [5]),
        (
            "questdb",
            "order_by",
            "sort_keys",
            [{"expr": "o_total", "direction": "DESC"}, {"expr": "o_id", "direction": "ASC"}],
        ),
        ("postgresql", "group_two_aggregates", "aggregation_functions", ["sum(o_total)", "count(o_id)"]),
        ("sqlite", "inner", "join_type", []),
        ("sqlite", "left", "join_type", ["left"]),
        ("sqlite", "semi", "join_type", ["semi"]),
        ("sqlite", "two_column_join", "join_conditions", ["c_region=? AND c_id=?"] * 2),
    ],
)
def test_parser_records_what_the_engine_printed(engine, shape, field, expected):
    assert _values(_engine_plan(engine, shape), field) == expected


def _postgres(node: dict):
    return PostgreSQLQueryPlanParser().parse_explain_output("q", json.dumps([{"Plan": node}]))


def test_postgresql_keeps_right_anti_join_and_index_condition():
    plan = _postgres(
        {
            "Node Type": "Hash Join",
            "Join Type": "Right Anti",
            "Hash Cond": "(t.b = c.c_id)",
            "Plans": [{"Node Type": "Index Scan", "Relation Name": "idx", "Index Cond": "(idx.a > 99990)"}],
        }
    )

    assert _values(plan, "join_type") == ["anti"]
    assert _values(plan, "filter_expressions") == ["(idx.a > 99990)"]


def test_postgresql_tells_except_from_intersect_and_nulls_order_apart():
    def set_operation(command: str):
        return _postgres({"Node Type": "SetOp", "Command": command}).plan_fingerprint

    def ordered(key: str):
        return _postgres({"Node Type": "Sort", "Sort Key": [key]}).plan_fingerprint

    assert len({set_operation(c) for c in ("Except", "Except All", "Intersect", "Intersect All")}) == 4
    assert ordered("orders.o_total DESC") != ordered("orders.o_total DESC NULLS LAST")


@pytest.mark.parametrize(
    ("operator", "expected"),
    [("UNION ALL", "Union"), ("UNION", "UnionDistinct"), ("EXCEPT", "Except"), ("INTERSECT", "Intersect")],
)
def test_sqlite_keeps_the_compound_operator(operator, expected):
    raw = f"2|0|MERGE ({operator})\n4|2|LEFT\n7|4|SCAN orders\n22|2|RIGHT\n25|22|SCAN customers"

    plan = SQLiteQueryPlanParser().parse_explain_output("q", raw)

    assert getattr(plan.logical_root.operator_type, "value", plan.logical_root.operator_type) == expected
    assert _values(plan, "join_type") == []


def test_sqlite_index_search_outside_a_join_matches_the_same_query_without_the_index():
    indexed = SQLiteQueryPlanParser().parse_explain_output("q", "3|0|SEARCH i USING INDEX i_a (a>? AND a<?)")
    unindexed = SQLiteQueryPlanParser().parse_explain_output("q", "3|0|SCAN i")

    assert _values(indexed, "filter_expressions") == []
    assert _values(indexed, "join_conditions") == []
    assert indexed.plan_fingerprint == unindexed.plan_fingerprint


def test_questdb_index_scan_column_is_not_taken_for_the_table():
    raw = (
        "PageFrame\n    Index forward scan on: sym deferred: true\n      symbolFilter: sym='a'\n"
        "      filter: 5<price\n    Frame forward scan on: trades"
    )

    plan = QuestDBQueryPlanParser().parse_explain_output("q", raw)

    assert _values(plan, "table_name") == ["trades"]
    assert _values(plan, "filter_expressions") == ["sym='a'", "5<price"]


def test_questdb_tells_union_from_union_all():
    branches = "\n    PageFrame\n        Frame forward scan on: a\n    PageFrame\n        Frame forward scan on: b"

    def fingerprint(operator: str) -> str:
        return QuestDBQueryPlanParser().parse_explain_output("q", operator + branches).plan_fingerprint

    assert fingerprint("Union") != fingerprint("Union All")


@pytest.mark.parametrize(
    ("parser", "fixture", "old", "new"),
    [
        (SingleStoreQueryPlanParser, "singlestore_captured_scan_filter", "> (100", "> (500"),
        (SingleStoreQueryPlanParser, "singlestore_captured_join", "o.o_cust = c.c_id", "o.o_id = c.c_id"),
        (SingleStoreQueryPlanParser, "singlestore_captured_aggregate", "SUM(orders", "MIN(orders"),
        (
            SingleStoreQueryPlanParser,
            "singlestore_captured_aggregate",
            "groups:[orders.o_cust]",
            "groups:[orders.o_id]",
        ),
        (SingleStoreQueryPlanParser, "singlestore_explain_sample", "revenue DESC", "revenue"),
        (SingleStoreQueryPlanParser, "singlestore_explain_sample", "limit:[10]", "limit:[20]"),
        (DorisQueryPlanParser, "doris_captured_scan_filter", "> 100.0", "> 500.0"),
        (
            DorisQueryPlanParser,
            "doris_verbose_captured_aggregate",
            "partial_sum(o_total[#4])",
            "partial_min(o_total[#4])",
        ),
        (DorisQueryPlanParser, "doris_verbose_captured_topn", "o_total[#6] DESC", "o_total[#6] ASC"),
        (DorisQueryPlanParser, "doris_verbose_captured_topn", "limit: 2", "limit: 9"),
    ],
)
def test_one_edited_token_in_recorded_output_changes_the_fingerprint(parser, fixture, old, new):
    recorded = (RECORDED / f"{fixture}.txt").read_text(encoding="utf-8")
    assert old in recorded

    before = parser().parse_explain_output("q", recorded)
    after = parser().parse_explain_output("q", recorded.replace(old, new))

    assert before.plan_fingerprint != after.plan_fingerprint


@pytest.mark.parametrize(
    ("qualifier", "expected"),
    [("LEFT_SEMI_JOIN broadcast", ["semi"]), ("NULL_AWARE_LEFT_ANTI_JOIN", ["anti"]), ("ASOF_JOIN", ["asof_join"])],
)
def test_doris_shape_join_type_is_not_defaulted_to_inner(qualifier, expected):
    raw = f"PhysicalResultSink\n--hashJoin[{qualifier}] hashCondition=((a.x = b.y)) otherCondition=((a.z > b.w))"

    plan = DorisQueryPlanParser().parse_explain_output("q", raw)

    assert _values(plan, "join_type") == expected
    null_aware = ["NullAware: true"] if qualifier.startswith("NULL_AWARE") else []
    assert _values(plan, "join_conditions") == ["(a.x = b.y)", "(a.z > b.w)", *null_aware]


@pytest.mark.parametrize("shape", ["left", "top_n"])
def test_cedardb_records_the_join_side_and_the_pushed_limit(shape):
    plan = _engine_plan("cedardb", shape)

    assert _values(plan, "join_type" if shape == "left" else "limit_count") == (["right"] if shape == "left" else [5])


def test_cedardb_benchmark_plans_keep_every_scan_and_stay_distinct():
    plans = {
        name: CedarDBQueryPlanParser().parse_explain_output(
            name, (RECORDED / f"cedardb_captured_{name}.txt").read_text(encoding="utf-8")
        )
        for name in ("tpch9", "tpch11", "tpch13", "tpcds41")
    }

    assert sorted(_values(plans["tpch9"], "table_name")) == [
        "lineitem",
        "nation",
        "orders",
        "part",
        "partsupp",
        "supplier",
    ]
    assert _values(plans["tpch13"], "join_type") == ["left"]
    assert len({plan.plan_fingerprint for plan in plans.values()}) == 4


def test_cedardb_unknown_operator_gives_no_partial_plan():
    raw = '{"plan": {"operator": "planroot", "input": {"operator": "teleport", "tablename": "t"}}}'

    assert CedarDBQueryPlanParser().parse_explain_output("q", raw) is None


def test_cedardb_analyzed_plan_adds_row_counts_without_changing_the_fingerprint():
    scan = {"operator": "tablescan", "tablename": "t", "cardinality": 499}

    def parse(node: dict):
        return CedarDBQueryPlanParser().parse_explain_output("q", json.dumps({"plan": node}))

    estimated = parse(scan)
    analyzed = parse({**scan, "analyzePlanId": 0, "analyzePlanCardinality": 12})

    assert analyzed.logical_root.properties == {"plan_rows": 499, "actual_rows": 12}
    assert analyzed.plan_fingerprint == estimated.plan_fingerprint


@pytest.mark.parametrize(("adapter_class", "buffers"), [(CedarDBAdapter, False), (PostgreSQLAdapter, True)])
def test_analyzed_capture_asks_only_for_options_the_engine_accepts(adapter_class, buffers):
    statements: list[str] = []

    class Cursor:
        def execute(self, statement: str) -> None:
            statements.append(statement)

        def fetchall(self) -> list[tuple[str]]:
            return [("{}",)]

        def close(self) -> None:
            pass

    class Connection:
        def cursor(self) -> Cursor:
            return Cursor()

    adapter = adapter_class.__new__(adapter_class)
    adapter.analyze_plans = True

    adapter.get_query_plan(Connection(), "SELECT 1")

    assert ("BUFFERS" in statements[0]) is buffers
    assert "ANALYZE" in statements[0] and "VERBOSE" in statements[0]
