from __future__ import annotations

import json
import sqlite3

import duckdb
import pytest

from benchbox.core.query_plans.comparison import QueryPlanComparator
from benchbox.core.query_plans.parsers.bigquery import BigQueryQueryPlanParser
from benchbox.core.query_plans.parsers.clickhouse import ClickHouseQueryPlanParser
from benchbox.core.query_plans.parsers.duckdb import DuckDBQueryPlanParser
from benchbox.core.query_plans.parsers.fabric_warehouse import FabricWarehouseQueryPlanParser
from benchbox.core.query_plans.parsers.firebolt import FireboltQueryPlanParser
from benchbox.core.query_plans.parsers.postgresql import PostgreSQLQueryPlanParser
from benchbox.core.query_plans.parsers.questdb import QuestDBQueryPlanParser
from benchbox.core.query_plans.parsers.redshift import RedshiftQueryPlanParser
from benchbox.core.query_plans.parsers.snowflake import SnowflakeQueryPlanParser
from benchbox.core.query_plans.parsers.sqlite import SQLiteQueryPlanParser
from benchbox.core.results.query_plan_models import JoinType, LogicalOperatorType, QueryPlanDAG

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _walk(operator):
    yield operator
    for child in operator.children:
        yield from _walk(child)


def _join(plan):
    return next(op for op in _walk(plan.logical_root) if op.operator_type == LogicalOperatorType.JOIN)


def _duckdb_plan(query):
    connection = duckdb.connect()
    connection.execute("CREATE TABLE a AS SELECT range AS i, range % 7 AS g FROM range(1000)")
    connection.execute("CREATE TABLE b AS SELECT * FROM a")
    raw = connection.execute(f"EXPLAIN (FORMAT JSON) {query}").fetchall()[0][1]
    return DuckDBQueryPlanParser().parse_explain_output("1", raw)


def _snowflake(join, expression):
    nodes = [
        {"id": 0, "operation": join, "expressions": [expression]},
        {"id": 1, "operation": "TableScan", "objects": ["DB.S.ORDERS"], "parentOperators": [0]},
        {"id": 2, "operation": "TableScan", "objects": ["DB.S.LINEITEM"], "parentOperators": [0]},
    ]
    return SnowflakeQueryPlanParser().parse_explain_output("1", json.dumps({"Operations": [nodes]}))


def _stage(number, name, steps, inputs=()):
    return {
        "name": f"S{number:02X}: {name}",
        "id": str(number),
        "inputStages": list(inputs),
        "steps": [{"kind": kind, "substeps": substeps} for kind, substeps in steps],
    }


def _bigquery(*stages):
    return BigQueryQueryPlanParser().parse_explain_output("1", json.dumps(stages))


def _bigquery_join(kind):
    return _bigquery(
        _stage(0, "Input", [("READ", ["$1:l_quantity", "FROM tpch.lineitem"])]),
        _stage(1, "Input", [("READ", ["$2:o_orderkey", "FROM tpch.orders"])]),
        _stage(2, "Join", [("READ", ["$1:l_quantity"]), ("JOIN", [f"{kind} ON $1 = $2"])], ["0", "1"]),
    )


def _firebolt(kind):
    return FireboltQueryPlanParser().parse_explain_output(
        "1",
        f"[0] Join [type={kind}] [condition: l_quantity = right_key]\n"
        " \\_[1] TableScan [table: orders]\n"
        " \\_[2] TableScan [table: lineitem]\n",
    )


def _fabric(kind):
    return FabricWarehouseQueryPlanParser().parse_explain_output(
        "1",
        f"  |--Hash Match({kind}, HASH:([l].[l_quantity])=([o].[right_key]))\n"
        "       |--Clustered Index Scan(OBJECT:([db].[dbo].[orders] AS [o]))\n"
        "       |--Clustered Index Scan(OBJECT:([db].[dbo].[lineitem] AS [l]))\n",
    )


@pytest.mark.parametrize(
    ("plan", "expected"),
    [
        (lambda: _snowflake("InnerJoin", "joinKey: (L_QUANTITY = RIGHT_KEY)"), JoinType.INNER),
        (lambda: _snowflake("LeftOuterJoin", "joinKey: (L_QUANTITY = K)"), JoinType.LEFT),
        (lambda: _snowflake("CartesianJoin", "L_QUANTITY"), JoinType.CROSS),
        (lambda: _bigquery_join("INNER HASH JOIN EACH WITH ALL"), JoinType.INNER),
        (lambda: _bigquery_join("LEFT OUTER HASH JOIN EACH WITH EACH"), JoinType.LEFT),
        (lambda: _firebolt("inner"), JoinType.INNER),
        (lambda: _firebolt("left"), JoinType.LEFT),
        (lambda: _fabric("Inner Join"), JoinType.INNER),
        (lambda: _fabric("Left Semi Join"), JoinType.SEMI),
        (lambda: _fabric("Left Anti Semi Join"), JoinType.ANTI),
    ],
)
def test_join_type_comes_from_the_declared_join_not_from_column_names(plan, expected):
    assert _join(plan()).join_type == expected


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("Async Filter workers: 1 filter: 0.05<l_discount", LogicalOperatorType.FILTER),
        ("Filter filter: l_discount>0.05", LogicalOperatorType.FILTER),
        ("Async Group By workers: 1", LogicalOperatorType.AGGREGATE),
        ("Count", LogicalOperatorType.AGGREGATE),
    ],
)
def test_questdb_operator_is_not_guessed_from_filter_text(line, expected):
    plan = QuestDBQueryPlanParser().parse_explain_output("1", f"{line}\n    Frame forward scan on: lineitem\n")

    assert plan.logical_root.operator_type == expected


@pytest.mark.parametrize(
    ("operator", "expected"),
    [
        ("Hash Join", JoinType.INNER),
        ("Hash Left Join", JoinType.LEFT),
        ("Hash Right Join", JoinType.RIGHT),
        ("Merge Left Join", JoinType.LEFT),
        ("Hash Full Join", JoinType.FULL),
        ("Hash IN Join", JoinType.SEMI),
        ("Hash NOT IN Join", JoinType.ANTI),
    ],
)
def test_redshift_joins_keep_their_type(operator, expected):
    cost = "(cost=1.00..2.00 rows=1 width=4)"
    plan = RedshiftQueryPlanParser().parse_explain_output(
        "1",
        f"XN {operator} DS_DIST_NONE  {cost}\n"
        f"  ->  XN Seq Scan on orders  {cost}\n"
        f"  ->  XN Hash  {cost}\n"
        f"        ->  XN Seq Scan on lineitem  {cost}\n",
    )

    assert plan.logical_root.operator_type == LogicalOperatorType.JOIN
    assert plan.logical_root.join_type == expected


def test_redshift_sort_merge_is_not_a_join():
    cost = "(cost=1.00..2.00 rows=1 width=4)"
    plan = RedshiftQueryPlanParser().parse_explain_output(
        "1", f"XN Merge  {cost}\n  Merge Key: o_orderkey\n  ->  XN Seq Scan on orders  {cost}\n"
    )

    assert plan.logical_root.operator_type == LogicalOperatorType.SORT


def test_bigquery_stage_keeps_printed_fields_in_the_fingerprint():
    steps = [
        ("READ", ["$1:k, $2:v", "FROM orders", "WHERE equal($2, 7)"]),
        ("READ", ["$3:k", "FROM items"]),
        ("JOIN", ["INNER HASH JOIN EACH WITH ALL ON $1 = $3"]),
        ("FILTER", ["greater($2, 12)"]),
        ("AGGREGATE", ["GROUP BY $4 := $1", "$5 := SUM($2)"]),
        ("SORT", ["$5 DESC", "LIMIT 100"]),
    ]
    stage = _stage(0, "Join+", steps)
    plan = _bigquery(stage)
    sort = plan.logical_root
    aggregate = sort.children[0]
    predicate = aggregate.children[0]
    join = predicate.children[0]
    scan = join.children[0]
    assert scan.filter_expressions == ["equal($2, 7)"] and scan.projection_expressions == ["$1:k, $2:v"]
    assert join.join_conditions == ["$1 = $3"]
    assert predicate.filter_expressions == ["greater($2, 12)"]
    assert aggregate.group_by_keys == ["$4 := $1"] and aggregate.aggregation_functions == ["$5 := SUM($2)"]
    assert sort.sort_keys == [{"expr": "$5", "direction": "DESC"}] and sort.limit_count == 100
    for old, new in [
        ("$2:v", "$2:x"),
        ("$2, 7", "$2, 8"),
        ("$1 =", "$2 ="),
        ("12", "13"),
        ("$4 := $1", "$4 := $2"),
        ("SUM", "AVG"),
        ("DESC", "ASC"),
        ("100", "101"),
    ]:
        assert _bigquery(json.loads(json.dumps(stage).replace(old, new))).plan_fingerprint != plan.plan_fingerprint


@pytest.mark.parametrize(
    ("lines", "kind"),
    [
        (["left_code = right_code"], None),
        (["LEFT OUTER HASH JOIN EACH WITH EACH", "ON left_code = right_code"], JoinType.LEFT),
        (["inner hash join on left_code = right_code"], JoinType.INNER),
        (["INNER HASH JOIN EACH WITH ALL left_code = right_code"], JoinType.INNER),
    ],
)
def test_bigquery_join_preserves_predicates_without_inferring_type_from_columns(lines, kind):
    steps = [("READ", ["FROM a"]), ("READ", ["FROM b"]), ("JOIN", lines)]
    stage = _stage(0, "Join+", steps)
    first = _bigquery(stage)
    assert first.logical_root.join_conditions == ["left_code = right_code"]
    assert first.logical_root.join_type == kind
    assert first.plan_fingerprint == _bigquery(stage).plan_fingerprint
    changed = json.loads(json.dumps(stage).replace("right_code", "right_id"))
    assert first.plan_fingerprint != _bigquery(changed).plan_fingerprint


def test_bigquery_sort_recognizes_separate_keys_but_not_nested_commas():
    def ordered(keys):
        return _bigquery(_stage(0, "Sort+", [("READ", ["FROM a"]), ("SORT", keys)]))

    first = ordered(["COALESCE($1, 'x,y') DESC, $2 ASC"])
    assert first.logical_root.sort_keys == [
        {"expr": "COALESCE($1, 'x,y')", "direction": "DESC"},
        {"expr": "$2", "direction": "ASC"},
    ]
    assert first.plan_fingerprint == ordered(["COALESCE($1, 'x,y') DESC", "$2 ASC"]).plan_fingerprint
    assert first.plan_fingerprint != ordered(["COALESCE($1, 'x,y') ASC, $2 ASC"]).plan_fingerprint
    assert first.plan_fingerprint != ordered(["$2 ASC, COALESCE($1, 'x,y') DESC"]).plan_fingerprint


def test_bigquery_coalesced_reads_bind_by_printed_label_not_input_order():
    plan = _bigquery(
        _stage(1, "Input", [("READ", ["FROM a"]), ("WRITE", ["TO __stage01_output"])]),
        _stage(2, "Input", [("READ", ["FROM b"]), ("WRITE", ["TO __stage02_output"])]),
        _stage(9, "Coalesce", [("READ", ["FROM __stage01_output"])], ["1"]),
        _stage(10, "Coalesce", [("READ", ["FROM __stage02_output"])], ["2"]),
        _stage(
            11,
            "Join",
            [
                ("READ", ["$1", "FROM __stage0A_output", "WHERE equal($1, 8)"]),
                ("READ", ["$2", "FROM __stage09_output"]),
                ("JOIN", ["INNER HASH JOIN ON $1 = $2"]),
            ],
            ["9", "10"],
        ),
    )
    left, right = plan.logical_root.children
    assert left.filter_expressions == ["equal($1, 8)"]
    assert left.children[0].children[0].table_name == "b"
    assert right.children[0].children[0].table_name == "a"


def test_bigquery_stage_keeps_every_operation_it_runs():
    plan = _bigquery(
        _stage(0, "Input", [("READ", ["FROM tpch.orders"]), ("WRITE", ["TO __stage00_output"])]),
        _stage(
            1,
            "Join+",
            [
                ("READ", ["FROM __stage00_output"]),
                ("READ", ["FROM tpch.lineitem"]),
                ("JOIN", ["INNER HASH JOIN EACH WITH ALL ON $1 = $2"]),
                ("AGGREGATE", ["GROUP BY $1"]),
                ("COMPUTE", ["$3 := divide($4, $5)"]),
                ("WRITE", ["TO __stage01_output"]),
            ],
            ["0"],
        ),
    )

    project = plan.logical_root
    aggregate = project.children[0]
    join = aggregate.children[0]
    assert project.operator_type == LogicalOperatorType.PROJECT
    assert aggregate.operator_type == LogicalOperatorType.AGGREGATE
    assert (join.operator_type, join.join_type) == (LogicalOperatorType.JOIN, JoinType.INNER)
    assert [(child.operator_type, child.table_name) for child in join.children] == [
        (LogicalOperatorType.SCAN, "tpch.orders"),
        (LogicalOperatorType.SCAN, "tpch.lineitem"),
    ]


@pytest.mark.parametrize(
    ("name", "kind", "expected"),
    [
        ("Output", "AGGREGATE", LogicalOperatorType.AGGREGATE),
        ("Output", "SORT", LogicalOperatorType.SORT),
        ("Input", "JOIN", LogicalOperatorType.JOIN),
        ("Output", "WRITE", LogicalOperatorType.PROJECT),
    ],
)
def test_bigquery_stage_name_does_not_hide_its_operation(name, kind, expected):
    plan = _bigquery(
        _stage(0, "Input", [("READ", ["FROM tpch.orders"])]),
        _stage(1, name, [("READ", ["FROM __stage00_output"]), (kind, ["$1"])], ["0"]),
    )

    assert plan.logical_root.operator_type == expected
    assert [child.table_name for child in plan.logical_root.children] == ["tpch.orders"]


def _shape(operator):
    name = operator.table_name or operator.operator_type.value
    return (name, *map(_shape, operator.children)) if operator.children else name


_READS = [("READ", [f"${n}:key", f"FROM {table}"]) for n, table in ((1, "a"), (2, "b"), (3, "c"))]


@pytest.mark.parametrize(
    ("steps", "expected"),
    [
        (
            [*_READS[:2], ("COMPUTE", ["$9 := f($2)"]), ("JOIN", ["INNER HASH JOIN ON $1 = $9"])],
            ("Join", "a", ("Project", "b")),
        ),
        (
            [*_READS[:2], ("FILTER", ["greater($1, 5)"]), ("JOIN", ["INNER HASH JOIN ON $1 = $2"])],
            ("Join", ("Filter", "a"), "b"),
        ),
        (
            [*_READS, ("JOIN", ["CROSS EACH WITH EACH"]), ("JOIN", ["CROSS EACH WITH EACH"])],
            ("Join", ("Join", "a", "b"), "c"),
        ),
        (
            [*_READS, ("JOIN", ["INNER HASH JOIN ON $2 = $3"]), ("JOIN", ["INNER HASH JOIN ON $1 = $2"])],
            ("Join", "a", ("Join", "b", "c")),
        ),
    ],
)
def test_bigquery_steps_attach_to_the_inputs_they_use(steps, expected):
    assert _shape(_bigquery(_stage(0, "Join+", steps)).logical_root) == expected


def test_bigquery_stage_inputs_keep_the_order_they_are_read_in():
    plan = _bigquery(
        _stage(0, "Input", [("READ", ["$1:key", "FROM b"]), ("WRITE", ["$1", "TO __stage00_output"])]),
        _stage(
            1,
            "Join+",
            [
                ("READ", ["$2:key", "FROM a"]),
                ("READ", ["$1", "FROM __stage00_output"]),
                ("FILTER", ["greater($1, 5)"]),
                ("JOIN", ["LEFT OUTER HASH JOIN ON $2 = $1"]),
            ],
            ["0"],
        ),
    )

    assert _shape(plan.logical_root) == ("Join", "a", ("Filter", ("Project", ("Project", "b"))))
    assert plan.logical_root.children[1].children[0].projection_expressions == ["$1"]


@pytest.mark.parametrize("write", [[], [("WRITE", ["TO __stage00_output"])]])
def test_bigquery_intermediate_read_keeps_predicate_and_column_order(write):
    source = _stage(0, "Input", [("READ", ["$1:k, $2:v", "FROM orders"]), *write])

    def read_stage(columns, threshold):
        read = ("READ", [columns, "FROM __stage00_output", f"WHERE equal($1, {threshold})"])
        return _bigquery(source, _stage(1, "Output", [read, ("WRITE", ["TO __stage01_output"])], ["0"]))

    base = read_stage("$1, $2", 10)
    assert _shape(base.logical_root) == ("Project", "orders")
    assert base.logical_root.filter_expressions == ["equal($1, 10)"]
    assert base.logical_root.projection_expressions == ["$1, $2"]
    changed = read_stage("$1, $2", 11)
    assert changed.plan_fingerprint != base.plan_fingerprint
    assert QueryPlanComparator().compare_plans(base, changed).similarity.overall_similarity < 1.0
    assert read_stage("$2, $1", 10).plan_fingerprint != base.plan_fingerprint
    assert read_stage("$1, $2", 10).plan_fingerprint == base.plan_fingerprint


def test_bigquery_window_and_ordered_output_are_not_stage_routing_metadata():
    def capture(analytic, output, target):
        return _bigquery(
            _stage(
                0,
                "Output",
                [
                    ("READ", ["$1:k, $2:v", "FROM orders"]),
                    ("ANALYTIC_FUNCTION", [analytic]),
                    ("WRITE", [*output, f"TO {target}", "BY HASH($1)"]),
                ],
            )
        )

    expression = "$3 := RANK() OVER (PARTITION BY $1 ORDER BY $2)"
    base = capture(expression, ["$1", "$3"], "__output")
    assert base.logical_root.projection_expressions == ["$1", "$3"]
    window = base.logical_root.children[0]
    assert window.operator_type == LogicalOperatorType.WINDOW
    assert window.projection_expressions == [expression]
    assert base.plan_fingerprint == capture(expression, ["$1", "$3"], "__stage02_output").plan_fingerprint
    for other in (
        capture(expression, ["$3", "$1"], "__output"),
        capture(expression.replace("RANK", "DENSE_RANK"), ["$1", "$3"], "__output"),
        capture(expression.replace("BY $1", "BY $2"), ["$1", "$3"], "__output"),
    ):
        assert base.plan_fingerprint != other.plan_fingerprint
        assert QueryPlanComparator().compare_plans(base, other).similarity.overall_similarity < 1.0


def test_bigquery_reading_a_stage_output_is_not_a_table_scan():
    plan = _bigquery(
        _stage(0, "Input", [("READ", ["FROM tpch.orders"])]),
        _stage(1, "Coalesce", [("READ", ["FROM __stage00_output"])], ["0"]),
    )

    scans = [op.table_name for op in _walk(plan.logical_root) if op.operator_type == LogicalOperatorType.SCAN]
    assert scans == ["tpch.orders"]


def test_duckdb_cross_join_survives_reload_and_comparison():
    plan = _duckdb_plan("SELECT * FROM a, b")
    join = _join(plan)
    reloaded = QueryPlanDAG.from_dict(json.loads(json.dumps(plan.to_dict())))

    assert join.join_type == JoinType.CROSS
    assert [child.table_name.rsplit(".")[-1] for child in join.children] == ["a", "b"]
    assert _join(reloaded).join_type == JoinType.CROSS
    assert reloaded.compute_plan_fingerprint() == plan.plan_fingerprint
    assert QueryPlanComparator().compare_plans(plan, reloaded).similarity.overall_similarity == 1.0


@pytest.mark.parametrize(
    ("query", "conditions"),
    [
        ("SELECT * FROM a JOIN b ON a.i = b.i AND a.g < b.g", ["i = i", "g < g"]),
        ("SELECT * FROM a LEFT JOIN b ON a.i * b.i > 5 OR a.g = b.g", ["((g = g) OR ((i * i) > 5))"]),
    ],
)
def test_duckdb_join_conditions_are_plain_expressions(query, conditions):
    assert _join(_duckdb_plan(query)).join_conditions == conditions


def test_duckdb_filter_is_a_plain_expression():
    plan = _duckdb_plan("SELECT g, count(*) FROM a GROUP BY g HAVING count(*) > 3")

    filters = [
        op.filter_expressions for op in _walk(plan.logical_root) if op.operator_type == LogicalOperatorType.FILTER
    ]
    assert filters == [["(count_star() > 3)"]]


def _identical(left, right):
    result = QueryPlanComparator().compare_plans(left, right)
    assert result.comparable
    assert result.plans_identical == (left.plan_fingerprint == right.plan_fingerprint)
    return result.plans_identical


_CLICKHOUSE_CONSTANT = """Expression ((Project names + (Projection + Change column names to column identifiers)))
Actions: INPUT : 0 -> o_id UInt32 : 0
         COLUMN Const(UInt8) -> 2 UInt8 : 1
         ALIAS o_id :: 0 -> __table1.o_id UInt32 : 2
         ALIAS __table1.o_id :: 2 -> o_id UInt32 : 0
Positions: 0 1
  ReadFromMergeTree (d.o)
  ReadType: Default
  Parts: 1
  Granules: 1
"""


def _clickhouse(text):
    return ClickHouseQueryPlanParser().parse_explain_output("1", text)


def test_clickhouse_output_order_and_unnamed_constants_are_compared():
    base = _clickhouse(_CLICKHOUSE_CONSTANT)
    for old, new in (("-> 2 UInt8", "-> 3 UInt8"), ("Positions: 0 1", "Positions: 1 0")):
        assert not _identical(base, _clickhouse(_CLICKHOUSE_CONSTANT.replace(old, new)))
    assert _identical(base, _clickhouse(_CLICKHOUSE_CONSTANT.replace("Parts: 1", "Parts: 9")))


def test_clickhouse_asof_inequality_and_kept_side_constructed():
    def join(kind, strictness, inequality="GREATER", filter_id=1):
        return _clickhouse(
            "Join (JOIN FillRightFirst)\n"
            f"Type: {kind}\n"
            f"Strictness: {strictness}\n"
            f"ASOF inequality: {inequality}\n"
            "Clauses: [(__table1.k) = (__table2.k)]\n"
            f"  Filter (Runtime filter)\n  Filter column: __applyFilter(_runtime_filter_{filter_id}, __table1.k)\n"
            "    ReadFromMergeTree (d.o)\n"
            "  ReadFromMergeTree (d.c)\n"
        )

    assert not _identical(join("INNER", "ASOF"), join("INNER", "ASOF", "GREATER_OR_EQUALS"))
    for strictness in ("SEMI", "ANTI"):
        assert not _identical(join("LEFT", strictness), join("RIGHT", strictness))
        assert _identical(join("RIGHT", strictness), join("RIGHT", strictness, filter_id=2))


def test_sqlite_correlated_subquery_differs_from_uncorrelated():
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE o (o_id INTEGER PRIMARY KEY, o_total INT)")
    connection.execute("CREATE TABLE c (c_id INTEGER PRIMARY KEY, c_region INT)")

    def plan(predicate):
        query = f"SELECT (SELECT count(*) FROM o WHERE {predicate}) FROM c"
        rows = connection.execute(f"EXPLAIN QUERY PLAN {query}").fetchall()
        text = "\n".join(f"{row[0]}|{row[1]}|{row[3]}" for row in rows)
        return SQLiteQueryPlanParser().parse_explain_output("1", text)

    correlated, uncorrelated = plan("o_total > c_region"), plan("o_total > 7")
    assert "CORRELATED" in correlated.raw_explain_output
    assert "CORRELATED" not in uncorrelated.raw_explain_output
    assert not _identical(correlated, uncorrelated)
    assert _identical(correlated, plan("o_total > c_region"))


def _pg(node_type, *plans, relationship="Outer", **fields):
    node = {"Node Type": node_type, "Total Cost": 1.0, **fields}
    if plans:
        node["Plans"] = [
            {**child, "Parent Relationship": child.get("Parent Relationship", relationship if index == 0 else "Inner")}
            for index, child in enumerate(plans)
        ]
    return node


def _pg_plan(node, cost=None):
    text = json.dumps([{"Plan": node}])
    if cost is not None:
        text = text.replace('"Total Cost": 1.0', f'"Total Cost": {cost}, "Actual Total Time": {cost}')
    return PostgreSQLQueryPlanParser().parse_explain_output("1", text)


def _pg_scan(direction="Forward", table="t"):
    return _pg("Index Scan", **{"Relation Name": table, "Scan Direction": direction})


def test_postgresql_scan_direction_counts_only_when_no_sort_sets_the_order_constructed():
    other = _pg("Seq Scan", **{"Relation Name": "u"})
    relied_on = {
        "root": lambda scan: scan,
        "limit below sort": lambda scan: _pg("Sort", _pg("Limit", scan), **{"Sort Key": ["x"]}),
        "nested loop outer": lambda scan: _pg("Nested Loop", scan, other),
        "merge join": lambda scan: _pg("Merge Join", scan, other),
        "gather merge": lambda scan: _pg("Gather Merge", scan),
        "sorted aggregate": lambda scan: _pg("Aggregate", scan, Strategy="Sorted"),
        "unique": lambda scan: _pg("Sort", _pg("Unique", scan), **{"Sort Key": ["x"]}),
        "ordered aggregate": lambda scan: _pg("Aggregate", scan, Strategy="Hashed", Output=["array_agg(x)"]),
        "subplan": lambda scan: _pg("Sort", other, {**scan, "Parent Relationship": "SubPlan"}, **{"Sort Key": ["x"]}),
        "plain aggregate without output": lambda scan: _pg("Aggregate", scan, Strategy="Plain"),
        "ordered having": lambda scan: _pg(
            "Aggregate", scan, Strategy="Plain", Output=["count(*)"], Filter="(array_agg(x) IS NOT NULL)"
        ),
        "max by limit": lambda scan: _pg(
            "Result", {**_pg("Limit", scan), "Parent Relationship": "InitPlan"}, Output=["$0"]
        ),
    }
    unused = {
        "sort": lambda scan: _pg("Sort", scan, **{"Sort Key": ["x"]}),
        "hash join": lambda scan: _pg("Hash Join", scan, _pg("Hash", other)),
        "nested loop inner": lambda scan: _pg("Nested Loop", other, scan),
        "hash aggregate": lambda scan: _pg("Aggregate", scan, Strategy="Hashed"),
        "gather": lambda scan: _pg("Gather", scan),
        "plain count": lambda scan: _pg("Aggregate", scan, Strategy="Plain", Output=["count(*)"]),
    }
    for name, wrap in (relied_on | unused).items():
        forward, backward = _pg_plan(wrap(_pg_scan())), _pg_plan(wrap(_pg_scan("Backward")))
        assert _identical(forward, backward) == (name in unused), name
        assert _identical(backward, _pg_plan(wrap(_pg_scan("Backward")), cost=9.5)), name


def test_postgresql_semi_join_kept_side_and_other_printed_details_constructed():
    def join(kind, cost=None):
        return _pg_plan(_pg("Hash Join", _pg_scan(), _pg("Hash", _pg_scan(table="u")), **{"Join Type": kind}), cost)

    for kind in ("Semi", "Anti"):
        assert not _identical(join(kind), join(f"Right {kind}"))
        assert _identical(join(f"Right {kind}"), join(f"Right {kind}", cost=7.0))

    for field, node_type, values in (
        ("Operation", "ModifyTable", ("Update", "Delete")),
        ("Function Name", "Function Scan", ("generate_series", "unnest")),
        ("Sort Key", "Merge Append", (["x"], ["x DESC"])),
    ):
        first, second = (_pg(node_type, _pg_scan(), **{field: value}) for value in values)
        assert not _identical(_pg_plan(first), _pg_plan(second)), node_type
        assert _identical(_pg_plan(first), _pg_plan(first, cost=7.0)), node_type


def test_questdb_scan_direction_counts_only_when_no_sort_sets_the_order_constructed():
    def plan(template, direction):
        scan = f"PageFrame\n    Row {direction} scan\n    Frame {direction} scan on: t"
        indent = next(line for line in template.splitlines() if "{scan}" in line).index("{")
        text = template.format(scan=scan.replace("\n", "\n" + " " * indent))
        return QuestDBQueryPlanParser().parse_explain_output("1", text)

    other = "PageFrame\n        Frame forward scan on: u"
    relied_on = (
        "{scan}",
        "Limit value: 10\n    {scan}",
        "Sort light\n    keys: [x]\n    Limit value: 10\n        {scan}",
        f"Hash Join Light\n    {{scan}}\n    Hash\n        {other}",
        "GroupBy vectorized: false\n  keys: [s]\n  values: [first(x)]\n    {scan}",
    )
    unused = (
        "Sort light\n  keys: [x]\n    {scan}",
        f"Hash Join Light\n    {other}\n    Hash\n        {{scan}}",
        "GroupBy vectorized: false\n  keys: [s]\n  values: [sum(x)]\n    {scan}",
        "Count\n    {scan}",
    )
    for template in (*relied_on, *unused):
        forward, backward = plan(template, "forward"), plan(template, "backward")
        assert _identical(forward, backward) == (template in unused), template
        assert _identical(backward, plan(template, "backward")), template


def test_fabric_scan_direction_and_kept_side_constructed():
    def scan(direction, table):
        return f"Clustered Index Scan(OBJECT:([db].[dbo].[{table}]), ORDERED {direction})"

    def ordered(parent, direction):
        text = f"  |--{parent}\n       |--{scan(direction, 't')}\n" if parent else f"  |--{scan(direction, 't')}\n"
        return FabricWarehouseQueryPlanParser().parse_explain_output("1", text)

    for parent, same in (
        (None, False),
        ("Top(TOP EXPRESSION:((10)))", False),
        ("Sort(ORDER BY:([x] ASC))", True),
        ("Hash Match(Aggregate, HASH:([x]))", True),
    ):
        assert _identical(ordered(parent, "FORWARD"), ordered(parent, "BACKWARD")) == same, parent
        assert _identical(ordered(parent, "BACKWARD"), ordered(parent, "BACKWARD")), parent
    for kind in ("Semi Join", "Anti Semi Join"):
        assert not _identical(_fabric(f"Left {kind}"), _fabric(f"Right {kind}"))
        assert _identical(_fabric(f"Right {kind}"), _fabric(f"Right {kind}"))
