import json
import re
from pathlib import Path

import pytest

from benchbox.core.query_plans.comparison import QueryPlanComparator, compare_query_plans, format_similarity
from benchbox.core.query_plans.parsers.registry import get_parser_for_platform
from benchbox.core.query_plans.parsers.text import scan_predicate
from benchbox.core.results.query_plan_models import (
    LogicalOperator,
    LogicalOperatorType,
    PhysicalOperator,
    QueryPlanDAG,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "query_plans"
FABRIC = (FIXTURES / "fabric_warehouse_showplan_sample.txt").read_text(encoding="utf-8")
REDSHIFT = """XN Merge  (cost=100.00..101.00 rows=10 width=8)
  Merge Key: o_totalprice
  ->  XN Sort  (cost=100.00..101.00 rows=10 width=8)
        Sort Key: o_totalprice, substring(o_comment, 1, 5) DESC
        ->  XN Seq Scan on orders  (cost=0.00..15.00 rows=10 width=8)
"""


REDSHIFT_CONSTRUCTED_WINDOW = """XN Window  (cost=100.00..101.00 rows=10 width=8)
  Partition: o_custkey
  Order: o_orderdate
  ->  XN Seq Scan on orders  (cost=0.00..15.00 rows=10 width=8)
"""


def _fixture(name):
    return (FIXTURES / name).read_text(encoding="utf-8")


DATAFUSION_CONSTRUCTED_SCAN = """DataSourceExec: file_groups={1 group: [[tmp/t.parquet]]}, projection=[id@0 + 1 as x], file_type=parquet, predicate=v@2 > 10, pruning_predicate=v_null_count@1 != row_count@2 AND v_max@0 > 10, required_guarantees=[]
"""
DATAFUSION_CAPTURED_FILTER = """FilterExec: v@1 > 10, projection=[id@0]
  RepartitionExec: partitioning=RoundRobinBatch(10), input_partitions=1
    DataSourceExec: file_groups={1 group: [[tmp/t.parquet]]}, projection=[id, v], file_type=parquet, predicate=v@2 > 10, pruning_predicate=v_null_count@1 != row_count@2 AND v_max@0 > 10, required_guarantees=[]
"""
DATAFUSION_CAPTURED_NULL_SAFE_JOIN = """HashJoinExec: mode=CollectLeft, join_type=Inner, on=[(id@0, id@0)], projection=[id@0], NullsEqual: true
  DataSourceExec: file_groups={1 group: [[tmp/t.parquet]]}, projection=[id], file_type=parquet
  DataSourceExec: file_groups={1 group: [[tmp/u.parquet]]}, projection=[id], file_type=parquet, predicate=DynamicFilter [ empty ], dynamic_rg_pruning=eligible
"""
LAKESAIL_CONSTRUCTED_CALCULATION = """== Physical Plan ==
ProjectionExec: expr=[#3@0 as x]
  DataSourceExec: file_groups={1 group: [[data/t.parquet]]}, projection=[id@0 + 1 as #3], file_type=parquet
"""
SPARK_CAPTURED_CACHED_SCAN = """== Physical Plan ==
Scan In-memory table t [id#9955L]
   +- InMemoryRelation [id#9955L, k#9956L, v#9957L], StorageLevel(disk, memory, deserialized, 1 replicas)
         +- *(1) ColumnarToRow
            +- BatchScan parquet file:/tmp/t.parquet[id#9955L, k#9956L, v#9957L] ParquetScan DataFilters: [], Format: parquet
"""
DATABEND_CAPTURED_CALCULATION = """EvalScalar
├── output columns: [x (#3)]
├── expressions: [t.id (#0) + 1]
├── estimated rows: 300.00
└── TableScan
    ├── table: default.default.t
    ├── scan id: 0
    ├── output columns: [id (#0)]
    └── estimated rows: 300.00
"""


DATABEND_CONSTRUCTED_LITERAL = DATABEND_CAPTURED_CALCULATION.replace("t.id (#0) + 1", "concat(t.id (#0), ' (#1)')")


def _postgres(node):
    return json.dumps([{"Plan": {"Total Cost": 12.5, "Actual Total Time": 3.25, **node}}])


SEQ_SCAN = {"Node Type": "Seq Scan", "Relation Name": "t"}
PG_RUN_CONDITION = _postgres(
    {"Node Type": "WindowAgg", "Run Condition": "(row_number() OVER (?) <= 5)", "Plans": [SEQ_SCAN]}
)
PG_SAMPLE = _postgres(
    {
        "Node Type": "Sample Scan",
        "Relation Name": "t",
        "Sampling Method": "system",
        "Sampling Parameters": ["'1'::real"],
        "Repeatable Seed": "'7'::double precision",
    }
)
PG_DISTANCE = _postgres(
    {"Node Type": "Index Scan", "Relation Name": "t", "Index Name": "i", "Order By": "(v <=> '[1]'::vector)"}
)
PG_HAVING = _postgres({"Node Type": "Aggregate", "Group Key": ["g"], "Filter": "(sum(v) > 300)", "Plans": [SEQ_SCAN]})
TRINO_WINDOW = json.dumps(
    {
        "id": "1",
        "name": "Window",
        "descriptor": {"partitionBy": "[a]", "orderBy": "[b ASC NULLS LAST]"},
        "details": ["r := rank() RANGE UNBOUNDED_PRECEDING CURRENT_ROW"],
        "children": [{"id": "2", "name": "TableScan", "descriptor": {"table": "memory:default.t"}, "children": []}],
    }
)
PRESTO_WINDOW = json.dumps(
    {
        "id": "1",
        "name": "Window",
        "identifier": "[partition by (a), order by (b ASC_NULLS_LAST)]",
        "details": "r := rank() RANGE UNBOUNDED_PRECEDING CURRENT_ROW (1:20)\n",
        "children": [{"id": "2", "name": "TableScan", "identifier": "[table = memory:default.t]", "children": []}],
    }
)
TRINO_CAPTURED_VALUES = json.dumps(
    {
        "0": {
            "id": "7",
            "name": "Output",
            "descriptor": {"columnNames": "[a]"},
            "details": ["a := field"],
            "children": [
                {
                    "id": "0",
                    "name": "Values",
                    "descriptor": {},
                    "details": ["(integer '1')", "(integer '2')"],
                    "children": [],
                }
            ],
        }
    }
)
TRINO_CAPTURED_FRAME = json.dumps(
    {
        "id": "5",
        "name": "Window",
        "descriptor": {"partitionBy": "[k]", "orderBy": "[id ASC NULLS LAST]"},
        "details": ["sum := sum(v) ROWS expr_0 PRECEDING CURRENT_ROW"],
        "children": [
            {
                "id": "1",
                "name": "ScanProject",
                "descriptor": {"table": "memory:default.t"},
                "details": ["expr_0 := bigint '2'", "id := id:bigint", "k := k:bigint", "v := v:bigint"],
                "children": [],
            }
        ],
    }
)
TRINO_CAPTURED_RANKING = json.dumps(
    {
        "id": "3",
        "name": "TopNRanking",
        "descriptor": {"partitionBy": "[k]", "orderBy": "[v ASC NULLS LAST]", "limit": "5"},
        "details": ["row_number := ROW_NUMBER"],
        "children": [{"id": "0", "name": "TableScan", "descriptor": {"table": "memory:default.t"}, "children": []}],
    }
)


def _constructed(name, **node):
    scan = {"id": "0", "name": "TableScan", "descriptor": {"table": "memory:default.t"}, "children": []}
    return json.dumps({"id": "1", "name": name, "children": [scan], **node})


TRINO_CONSTRUCTED_ROW_NUMBER = _constructed(
    "RowNumber", descriptor={"partitionBy": "[k]", "limit": "5"}, details=["row_number := row_number()"]
)
TRINO_CONSTRUCTED_PUSHDOWN = json.dumps(
    {
        "id": "1",
        "name": "TableScan",
        "descriptor": {"table": "hive:default:t"},
        "details": ["id := id:bigint", "v:bigint:REGULAR", "    :: [[5, 9]]"],
        "children": [],
    }
)
PRESTO_CONSTRUCTED_PUSHDOWN = json.dumps(
    {
        "id": "1",
        "name": "TableScan",
        "identifier": "[table = hive:default:t]",
        "details": "id := id:bigint (1:8)\nv:bigint:REGULAR\n    :: [[5, 9]]\n",
        "children": [],
    }
)
TRINO_CONSTRUCTED_GROUPING_SETS = _constructed(
    "GroupId", descriptor={"symbols": "[[k, g], [k], []]"}, details=["k$gid := k", "g$gid := g"]
)
PRESTO_CONSTRUCTED_GROUPING_SETS = _constructed(
    "GroupId", identifier="[[k, g], [k], []]", details="k$gid := k (1:8)\ng$gid := g (1:11)\n"
)
TRINO_CONSTRUCTED_SAMPLE = _constructed("Sample", descriptor={"type": "BERNOULLI", "ratio": "0.1"}, details=[])
PRESTO_CONSTRUCTED_ROW_NUMBER = _constructed(
    "RowNumberPartial", identifier="[partition by (k), limit = 5]", details="row_number := row_number() (1:9)\n"
)
PRESTO_CAPTURED_RANKING = _constructed(
    "TopNRowNumber",
    identifier="[partition by (k), order by (v ASC_NULLS_LAST) limit 5][$hashvalue]",
    details="row_number := row_number() \n",
)
TRINO_CONSTRUCTED_COLUMN = json.dumps(
    {
        "id": "1",
        "name": "ScanProject",
        "descriptor": {"table": "memory:default.t"},
        "details": ["expr := (id + bigint '1')", "id := id:bigint"],
        "children": [],
    }
)
PRESTO_CAPTURED_SAMPLE = json.dumps(
    {
        "id": "1",
        "name": "Sample",
        "identifier": "[SYSTEM: 0.1]",
        "details": "",
        "children": [{"id": "0", "name": "TableScan", "identifier": "[table = memory:default.t]", "children": []}],
    }
)
PRESTO_CAPTURED_VALUES = json.dumps(
    {
        "id": "7",
        "name": "Output",
        "identifier": "[a]",
        "details": "a := field (1:23)\n",
        "children": [{"id": "0", "name": "Values", "details": "(INTEGER'1')\n(INTEGER'2')\n", "children": []}],
    }
)
PG_CAPTURED_FRAME = _postgres(
    {
        "Node Type": "WindowAgg",
        "Output": ["id", "sum(v) OVER w1", "k"],
        "Window": "w1 AS (PARTITION BY t.k ORDER BY t.id ROWS '2'::bigint PRECEDING)",
        "Plans": [SEQ_SCAN],
    }
)
PG_GROUPING_SETS = _postgres(
    {
        "Node Type": "Aggregate",
        "Strategy": "Mixed",
        "Output": ["k", "g", "sum(v)"],
        "Grouping Sets": [{"Hash Keys": [["k", "g"]]}, {"Sort Key": ["g"], "Group Keys": [["g"], []]}],
        "Plans": [SEQ_SCAN],
    }
)
PG_CAPTURED_FUNCTION = _postgres(
    {
        "Node Type": "Function Scan",
        "Function Name": "generate_series",
        "Output": ["x"],
        "Function Call": "generate_series(1, 10)",
    }
)
DUCKDB_SCAN = {"name": "SEQ_SCAN", "extra_info": {"Table": "memory.main.t"}, "children": []}
DUCKDB_SCAN_SAMPLE = json.dumps(
    [{**DUCKDB_SCAN, "extra_info": {"Table": "memory.main.t", "Sample Method": "System: 10.0%"}}]
)
DUCKDB_CAPTURED_WINDOW = json.dumps(
    [
        {
            "name": "WINDOW",
            "extra_info": {
                "Projections": "row_number() OVER (PARTITION BY k ORDER BY id ASC NULLS LAST ROWS 2 PRECEDING)",
                "Estimated Cardinality": "100",
            },
            "children": [DUCKDB_SCAN],
        }
    ]
)
DUCKDB_RESERVOIR = json.dumps(
    [{"name": "RESERVOIR_SAMPLE", "extra_info": {"Sample Size": "20.0%"}, "children": [DUCKDB_SCAN]}]
)


CASES = (
    ("datafusion", DATAFUSION_CONSTRUCTED_SCAN, "id@0 + 1", "id@0 + 2"),
    ("datafusion", DATAFUSION_CONSTRUCTED_SCAN, " predicate=v@2 > 10", " predicate=v@2 > 20"),
    ("datafusion", DATAFUSION_CAPTURED_FILTER, "projection=[id, v]", "projection=[k, v]"),
    ("datafusion", DATAFUSION_CAPTURED_FILTER, "RepartitionExec", "CoalescePartitionsExec"),
    ("datafusion", DATAFUSION_CAPTURED_NULL_SAFE_JOIN, ", NullsEqual: true", ""),
    ("lakesail", LAKESAIL_CONSTRUCTED_CALCULATION, "expr=[#3@0 as x]", "expr=[#3@0 as x, #3@0 as y]"),
    (
        "lakesail",
        _fixture("lakesail_captured_scan_filter.txt"),
        "projection=[o_id, o_total], file",
        "projection=[o_cust, o_total], file",
    ),
    ("spark", _fixture("spark_captured_scan_filter.txt"), "ColumnarToRow", "Exchange"),
    ("databend", DATABEND_CAPTURED_CALCULATION, "+ 1", "+ 2"),
    ("databend", DATABEND_CAPTURED_CALCULATION, "[id (#0)]", "[k (#0)]"),
    ("databend", DATABEND_CONSTRUCTED_LITERAL, "' (#1)'", "' (#2)'"),
    ("fabric_warehouse", FABRIC, "[revenue] DESC", "[revenue] ASC"),
    ("fabric_warehouse", FABRIC, "SUM([l]", "MIN([l]"),
    ("fabric_warehouse", FABRIC, "SEEK:([l].[l_orderkey]", "SEEK:([l].[l_partkey]"),
    ("fabric_warehouse", FABRIC, "HASH:([o].[o_orderkey])", "HASH:([o].[o_custkey])"),
    ("redshift", REDSHIFT, "Sort Key: o_totalprice", "Sort Key: o_orderdate"),
    ("redshift", REDSHIFT, "5) DESC", "5)"),
    ("redshift", REDSHIFT, "Merge Key: o_totalprice", "Merge Key: o_orderdate"),
    ("redshift", REDSHIFT_CONSTRUCTED_WINDOW, "Partition: o_custkey", "Partition: o_orderkey"),
    ("redshift", REDSHIFT_CONSTRUCTED_WINDOW, "Order: o_orderdate", "Order: o_orderdate DESC"),
    ("trino", TRINO_WINDOW, "rank()", "row_number()"),
    ("trino", TRINO_WINDOW, "[a]", "[c]"),
    ("trino", TRINO_WINDOW, "b ASC", "b DESC"),
    ("presto", PRESTO_WINDOW, "rank()", "row_number()"),
    ("presto", PRESTO_WINDOW, "partition by (a)", "partition by (c)"),
    ("presto", PRESTO_WINDOW, "b ASC", "b DESC"),
    ("postgresql", PG_RUN_CONDITION, "<= 5", "<= 10"),
    ("postgresql", PG_SAMPLE, "'1'", "'10'"),
    ("postgresql", PG_SAMPLE, "'7'", "'8'"),
    ("postgresql", PG_DISTANCE, "<=>", "<->"),
    ("postgresql", PG_HAVING, "> 300", "> 1"),
    ("duckdb", DUCKDB_SCAN_SAMPLE, "10.0%", "20.0%"),
    ("duckdb", DUCKDB_RESERVOIR, "20.0%", "5 rows"),
    ("duckdb", DUCKDB_CAPTURED_WINDOW, "row_number()", "rank()"),
    ("duckdb", DUCKDB_CAPTURED_WINDOW, "id ASC", "id DESC"),
    ("duckdb", DUCKDB_CAPTURED_WINDOW, "2 PRECEDING", "5 PRECEDING"),
    ("postgresql", PG_CAPTURED_FRAME, "'2'", "'5'"),
    ("postgresql", PG_CAPTURED_FUNCTION, "1, 10", "1, 20"),
    ("postgresql", PG_GROUPING_SETS, '[["k", "g"]]', '[["k"]]'),
    ("postgresql", PG_GROUPING_SETS, '[["g"], []]', '[["g"]]'),
    ("trino", TRINO_CAPTURED_FRAME, "bigint '2'", "bigint '5'"),
    ("trino", TRINO_CAPTURED_RANKING, "[k]", "[g]"),
    ("trino", TRINO_CAPTURED_RANKING, "ROW_NUMBER", "RANK"),
    ("trino", TRINO_CAPTURED_RANKING, "v ASC", "v DESC"),
    ("trino", TRINO_CAPTURED_RANKING, '"5"', '"9"'),
    ("trino", TRINO_CONSTRUCTED_ROW_NUMBER, "[k]", "[g]"),
    ("trino", TRINO_CONSTRUCTED_ROW_NUMBER, '"5"', '"9"'),
    ("trino", TRINO_CONSTRUCTED_SAMPLE, "0.1", "0.2"),
    ("trino", TRINO_CONSTRUCTED_GROUPING_SETS, "[k], []", "[g]"),
    ("presto", PRESTO_CONSTRUCTED_GROUPING_SETS, "[k], []", "[g]"),
    ("trino", TRINO_CONSTRUCTED_PUSHDOWN, "[[5, 9]]", "[[5, 8]]"),
    ("trino", TRINO_CONSTRUCTED_PUSHDOWN, "v:bigint", "k:bigint"),
    ("presto", PRESTO_CONSTRUCTED_PUSHDOWN, "[[5, 9]]", "[[5, 8]]"),
    ("presto", PRESTO_CONSTRUCTED_PUSHDOWN, "v:bigint", "k:bigint"),
    ("presto", PRESTO_CONSTRUCTED_ROW_NUMBER, "(k)", "(g)"),
    ("presto", PRESTO_CONSTRUCTED_ROW_NUMBER, "limit = 5", "limit = 9"),
    ("presto", PRESTO_CAPTURED_RANKING, "(k)", "(g)"),
    ("presto", PRESTO_CAPTURED_RANKING, "v ASC", "v DESC"),
    ("presto", PRESTO_CAPTURED_RANKING, "limit 5", "limit 9"),
    ("trino", TRINO_CAPTURED_VALUES, "integer '2'", "integer '3'"),
    ("trino", TRINO_CONSTRUCTED_COLUMN, "bigint '1'", "bigint '2'"),
    ("presto", PRESTO_CAPTURED_SAMPLE, "0.1", "0.2"),
    ("presto", PRESTO_CAPTURED_VALUES, "INTEGER'2'", "INTEGER'3'"),
)


@pytest.mark.parametrize("platform", sorted({case[0] for case in CASES}))
def test_changed_printed_detail_is_a_reported_difference(platform):
    parser = get_parser_for_platform(platform)
    for _, text, old, new in (case for case in CASES if case[0] == platform):
        case = f"{old} -> {new}"
        assert text.count(old) == 1, case
        original = parser.parse_explain_output("q1", text)
        assert compare_query_plans(original, parser.parse_explain_output("q1", text)).plans_identical, case

        changed = compare_query_plans(original, parser.parse_explain_output("q1", text.replace(old, new)))
        assert changed.comparable, case
        assert not changed.plans_identical, case
        assert changed.similarity.property_mismatches == 1, case
        assert changed.similarity.overall_similarity < 1.0, case
        assert "100" not in changed.summary, case


def test_cost_and_timing_changes_leave_postgresql_plans_identical():
    parser = get_parser_for_platform("postgresql")
    original = parser.parse_explain_output("q1", PG_HAVING)
    rerun = parser.parse_explain_output("q1", PG_HAVING.replace("3.25", "99.5").replace("12.5", "40.0"))
    assert compare_query_plans(original, rerun).plans_identical


def test_renaming_the_database_leaves_fabric_plans_identical():
    parser = get_parser_for_platform("fabric_warehouse")
    text = (
        "  |--Sort(ORDER BY:([tpch].[dbo].[orders].[o_orderkey] ASC))\n"
        "       |--Table Scan(OBJECT:([tpch].[dbo].[orders]), WHERE:([tpch].[dbo].[orders].[o_orderkey]>(5)))"
    )
    original = parser.parse_explain_output("q1", text)
    assert compare_query_plans(
        original, parser.parse_explain_output("q1", text.replace("tpch", "other"))
    ).plans_identical
    for old, new in ((".[orders].", ".[lineitem]."), (".[dbo].[orders].", ".[sales].[orders]."), ("(5)", "(9)")):
        changed = compare_query_plans(original, parser.parse_explain_output("q1", text.replace(old, new)))
        assert not changed.plans_identical, new


def test_moving_query_text_leaves_presto_plans_identical():
    parser = get_parser_for_platform("presto")
    original = parser.parse_explain_output("q1", PRESTO_CAPTURED_VALUES)
    moved = parser.parse_explain_output("q1", PRESTO_CAPTURED_VALUES.replace("(1:23)", "(4:7)"))
    assert compare_query_plans(original, moved).plans_identical


def _plan(**fields):
    root = LogicalOperator(operator_type=LogicalOperatorType.WINDOW, operator_id="1", **fields)
    plan = QueryPlanDAG(query_id="q1", platform="duckdb", logical_root=root)
    return plan


def _step(name):
    root = LogicalOperator(LogicalOperatorType.OTHER, "1", physical_operator=PhysicalOperator(name, "p1"))
    return QueryPlanDAG(query_id="q1", platform="duckdb", logical_root=root)


def test_unrecognised_steps_differ_by_name_but_not_by_generated_id():
    cases = [
        ("Exchange", "BroadcastExchange", False),
        ("TopK2Phase", "TopK3Phase", False),
        ("Merge 2", "Merge 3", False),
        ("Shuffle#12", "Shuffle#97", True),
        ("Gather (3)", "Gather (8)", True),
        ("Exchange", "Exchange", True),
    ]
    for left, right, identical in cases:
        result = compare_query_plans(_step(left), _step(right))
        assert result.plans_identical is identical, (left, right)
        assert (result.similarity.property_mismatches == 0) is identical, (left, right)


def test_a_changed_scan_column_differs_on_spark_while_new_expression_ids_do_not():
    parser = get_parser_for_platform("spark")
    text = _fixture("spark_captured_scan_filter.txt")
    original = parser.parse_explain_output("q1", text)
    renumbered = parser.parse_explain_output("q1", re.sub(r"#(\d+)", lambda match: f"#{int(match[1]) + 500}", text))
    changed = parser.parse_explain_output("q1", text.replace("orders[o_id#", "orders[o_cust#"))
    assert compare_query_plans(original, renumbered).plans_identical
    assert not compare_query_plans(original, changed).plans_identical


def test_new_expression_ids_leave_cached_spark_tables_identical():
    parser = get_parser_for_platform("spark")
    original = parser.parse_explain_output("q1", SPARK_CAPTURED_CACHED_SCAN)
    renumbered = parser.parse_explain_output("q1", re.sub(r"#99(\d+)", r"#12\1", SPARK_CAPTURED_CACHED_SCAN))
    changed = parser.parse_explain_output("q1", SPARK_CAPTURED_CACHED_SCAN.replace("t [id#9955L]", "t [k#9956L]"))
    assert compare_query_plans(original, renumbered).plans_identical
    assert not compare_query_plans(original, changed).plans_identical


def test_run_time_filters_are_removed_without_joining_their_neighbours():
    runtime = "DynamicFilter [ id@0 >= 1 ]"
    for conditions, expected in (
        (["a > 1", runtime, "b > 2"], "a > 1 AND b > 2"),
        (["a > 1", runtime, runtime], "a > 1"),
        ([runtime, runtime, "b > 2"], "b > 2"),
        ([runtime, runtime], None),
    ):
        details = f"predicate={' AND '.join(conditions)}, pruning_predicate=x"
        assert scan_predicate(details) == expected, conditions


def test_unrecognised_sqlite_steps_differ_by_text():
    parser = get_parser_for_platform("sqlite")
    original, repeated, changed = (
        parser.parse_explain_output("q1", f"2|0|{step} recent\n3|2|SCAN t")
        for step in ("CO-ROUTINE", "CO-ROUTINE", "MATERIALIZE")
    )
    placeholder = parser.parse_explain_output("q1", "2|0|SCAN t\n3|0|SEARCH u USING INDEX i (a=?)").logical_root
    assert placeholder.unrecognized_step is None and len(placeholder.children) == 2
    assert compare_query_plans(original, repeated).plans_identical
    assert not compare_query_plans(original, changed).plans_identical


def test_lakesail_calculation_pushed_into_the_scan_is_compared():
    parser = get_parser_for_platform("lakesail")
    original = parser.parse_explain_output("q1", LAKESAIL_CONSTRUCTED_CALCULATION)
    changed = parser.parse_explain_output("q1", LAKESAIL_CONSTRUCTED_CALCULATION.replace("+ 1", "+ 2"))
    renumbered = parser.parse_explain_output("q1", LAKESAIL_CONSTRUCTED_CALCULATION.replace("#3", "#8"))
    assert not compare_query_plans(original, changed).plans_identical
    assert compare_query_plans(original, renumbered).plans_identical


def test_every_fingerprinted_field_is_compared_whatever_the_operator():
    compare = QueryPlanComparator()._compare_operator_trees
    for left, right in (
        ({"filter_expressions": ["a", "a"]}, {"filter_expressions": ["a"]}),
        ({"aggregation_functions": ["rank()"]}, {"aggregation_functions": ["row_number()"]}),
        ({"join_conditions": ["a = b"]}, {}),
        ({"table_name": "t"}, {"table_name": "u"}),
        ({"sort_keys": [{"expr": "a", "direction": "ASC"}]}, {"sort_keys": []}),
    ):
        result = compare(_plan(**left).logical_root, _plan(**right).logical_root)
        assert [diff.diff_type for diff in result] == ["property_mismatch"], left


def test_only_equal_plans_display_as_fully_similar():
    cases = [(1.0, 1), (0.9999, 1), (0.996, 0), (1.0, 0), (0.873, 1)]
    assert [format_similarity(*case) for case in cases] == ["100.0%", "99.9%", "99%", "100%", "87.3%"]
