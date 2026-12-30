from __future__ import annotations

import json

import duckdb
import pytest

from benchbox.core.query_plans.comparison import QueryPlanComparator
from benchbox.core.query_plans.parsers.bigquery import BigQueryQueryPlanParser
from benchbox.core.query_plans.parsers.duckdb import DuckDBQueryPlanParser
from benchbox.core.query_plans.parsers.fabric_warehouse import FabricWarehouseQueryPlanParser
from benchbox.core.query_plans.parsers.firebolt import FireboltQueryPlanParser
from benchbox.core.query_plans.parsers.questdb import QuestDBQueryPlanParser
from benchbox.core.query_plans.parsers.redshift import RedshiftQueryPlanParser
from benchbox.core.query_plans.parsers.snowflake import SnowflakeQueryPlanParser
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
