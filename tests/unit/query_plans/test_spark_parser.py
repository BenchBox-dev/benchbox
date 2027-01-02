import re
from pathlib import Path

import pytest

from benchbox.core.query_plans.parsers.registry import get_parser_for_platform
from benchbox.core.query_plans.parsers.spark import SparkQueryPlanParser
from benchbox.core.results.query_plan_models import LogicalOperator, LogicalOperatorType

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]

_FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "query_plans"


def _load(name: str) -> str:
    return (_FIXTURES / name).read_text()


def _collect(op: LogicalOperator) -> list[LogicalOperator]:
    nodes = [op]
    for child in op.children:
        nodes.extend(_collect(child))
    return nodes


@pytest.fixture()
def parser():
    return SparkQueryPlanParser()


class TestSparkPhysicalPlan:
    @pytest.mark.parametrize(
        ("scan", "columns", "filters"),
        [
            ("BatchScan t DataFilters: [(v#2 > 9)], Format: parquet", None, ["(v > 9)"]),
            ("Scan ExistingRDD PushedFilters: [IsNotNull(x)], ReadSchema: struct<x:int>", None, ["IsNotNull(x)"]),
            ("BatchScan t PartitionFilters: [(d#1 = 3)]", None, ["(d = 3)"]),
            ("Scan parquet db.t Location: InMemoryFileIndex[file:/a]", None, None),
            ("BatchScan parquet file:/tmp/t.parquet[k#2L] ParquetScan DataFilters: [(k#2L > 9)]", ["k"], ["(k > 9)"]),
        ],
    )
    def test_only_a_bracket_list_before_named_scan_details_holds_columns(self, parser, scan, columns, filters):
        root = parser.parse_explain_output("1", f"== Physical Plan ==\n{scan}").logical_root

        assert (root.projection_expressions, root.filter_expressions) == (columns, filters)

    def test_photon_fields_are_semantic_but_attribute_ids_and_footer_are_not(self, parser):
        text = (
            "== Physical Plan ==\nPhotonTopK(limit=10, sortOrder=[k#1 DESC NULLS LAST])\n"
            "+- PhotonGroupingAgg(keys=[k#1], functions=[partial_sum(v#2) AS (sum#4)], output=[k#1, sum#4])\n"
            "   +- PhotonProject [k#1, v#2]\n"
            "      +- PhotonBroadcastHashJoin [k#1], [id#3], Inner, BuildLeft, false\n"
            "         :- PhotonScan parquet db.t[k#1,v#2] DataFilters: [(v#2 > 9)], Format: parquet\n"
            "         +- PhotonScan parquet db.s[id#3] DataFilters: [isnotnull(id#3)]\n"
            "== Photon Explanation ==\nThe following operations are missing"
        )
        plan = parser.parse_explain_output("1", text)
        top, agg, project, join, left, right = _collect(plan.logical_root)
        assert top.limit_count == 10 and top.sort_keys == [{"expr": "k NULLS LAST", "direction": "DESC"}]
        assert agg.group_by_keys == ["k"] and agg.aggregation_functions == ["partial_sum(v) AS (sum)"]
        assert project.projection_expressions == ["k", "v"]
        assert join.join_conditions == ["k = id"]
        assert left.filter_expressions == ["(v > 9)"] and right.filter_expressions == ["isnotnull(id)"]
        renumbered = re.sub(r"#(\d+)", r"#90\1", text)
        assert parser.parse_explain_output("1", renumbered).plan_fingerprint == plan.plan_fingerprint
        for old, new in [
            ("keys=[k", "keys=[v"),
            ("partial_sum", "partial_avg"),
            ("Project [k#1, v#2]", "Project [v#2]"),
            ("Join [k", "Join [v"),
            ("> 9", "> 8"),
            ("DESC", "ASC"),
        ]:
            assert parser.parse_explain_output("1", text.replace(old, new)).plan_fingerprint != plan.plan_fingerprint

    def test_lakesail_resolves_optimized_away_projection_without_changing_literals(self, parser):
        text = (
            "== Optimized Logical Plan ==\n  Projection: lineitem.l_orderkey AS #16\n"
            '== Physical Plan ==\nHashJoinExec: join_type=Inner, on=[(#32@0, #16@0)], filter=label = Utf8("#16")\n'
            "  ProjectionExec: expr=[o_orderkey@0 as #32]\n"
            "  DataSourceExec: projection=[l_orderkey]"
        )
        plan = parser.parse_explain_output("8", text)
        assert plan.logical_root.join_conditions == ["o_orderkey = l_orderkey", 'label = Utf8("#16")']
        renumbered = text.replace("AS #16", "AS #99").replace("#16@", "#99@")
        assert parser.parse_explain_output("8", renumbered).plan_fingerprint == plan.plan_fingerprint
        changed = text.replace("lineitem.l_orderkey", "lineitem.l_partkey")
        assert parser.parse_explain_output("8", changed).plan_fingerprint != plan.plan_fingerprint

    def test_velox_codegen_scan_survives_formatted_explain(self, parser):
        text = (
            "== Physical Plan ==\nVeloxColumnarToRow (3)\n"
            "+- ^ FilterExecTransformer (2)\n"
            "   +- ^ FileSourceScanExecTransformer parquet spark_catalog.default.lineitem (1)\n\n"
            "(1) FileSourceScanExecTransformer parquet spark_catalog.default.lineitem\n"
            "Output [1]: [l_quantity#1]"
        )
        plan = parser.parse_explain_output("q1", text)
        root, predicate, scan = _collect(plan.logical_root)
        assert root.physical_operator.operator_type == "VeloxColumnarToRow"
        assert predicate.operator_type == LogicalOperatorType.FILTER
        assert scan.table_name == "spark_catalog.default.lineitem"
        other = parser.parse_explain_output("q1", text.replace("lineitem", "orders"))
        assert plan.plan_fingerprint != other.plan_fingerprint

    def test_parses_to_valid_dag(self, parser):
        dag = parser.parse_explain_output("q1", _load("spark_explain_sample.txt"))
        assert dag is not None
        assert dag.logical_root is not None
        assert dag.plan_fingerprint is not None
        assert dag.platform == "spark"

    def test_only_physical_section_parsed(self, parser):
        dag = parser.parse_explain_output("q2", _load("spark_explain_sample.txt"))
        assert dag.logical_root.operator_type == LogicalOperatorType.AGGREGATE
        assert dag.logical_root.physical_operator.operator_type == "HashAggregate"

    def test_tree_has_join_over_two_scans(self, parser):
        dag = parser.parse_explain_output("q3", _load("spark_explain_sample.txt"))
        nodes = _collect(dag.logical_root)
        types = [n.operator_type for n in nodes]
        assert LogicalOperatorType.JOIN in types
        assert types.count(LogicalOperatorType.SCAN) == 2
        tables = {n.table_name for n in nodes if n.table_name}
        assert tables == {"default.lineitem", "default.orders"}

    def test_bare_physical_plan_without_header(self, parser):
        bare = "*(1) Filter isnotnull(x#1)\n+- FileScan parquet default.t[x#1]\n"
        dag = parser.parse_explain_output("q4", bare)
        assert dag is not None
        types = [n.operator_type for n in _collect(dag.logical_root)]
        assert types == [LogicalOperatorType.FILTER, LogicalOperatorType.SCAN]


class TestSparkOperatorNormalization:
    def test_map_operator_type(self):
        cases = [
            ("FileScan", LogicalOperatorType.SCAN),
            ("BatchScan", LogicalOperatorType.SCAN),
            ("InMemoryTableScan", LogicalOperatorType.SCAN),
            ("Filter", LogicalOperatorType.FILTER),
            ("Project", LogicalOperatorType.PROJECT),
            ("HashAggregate", LogicalOperatorType.AGGREGATE),
            ("ObjectHashAggregate", LogicalOperatorType.AGGREGATE),
            ("SortAggregate", LogicalOperatorType.AGGREGATE),
            ("BroadcastHashJoin", LogicalOperatorType.JOIN),
            ("SortMergeJoin", LogicalOperatorType.JOIN),
            ("BroadcastNestedLoopJoin", LogicalOperatorType.JOIN),
            ("ShuffledHashJoin", LogicalOperatorType.JOIN),
            ("Sort", LogicalOperatorType.SORT),
            ("TakeOrderedAndProject", LogicalOperatorType.SORT),
            ("GlobalLimit", LogicalOperatorType.LIMIT),
            ("CollectLimit", LogicalOperatorType.LIMIT),
            ("Window", LogicalOperatorType.WINDOW),
            ("Union", LogicalOperatorType.UNION),
            ("Exchange", LogicalOperatorType.OTHER),
            ("BroadcastExchange", LogicalOperatorType.OTHER),
            ("ColumnarToRow", LogicalOperatorType.OTHER),
        ]
        assert [(name, SparkQueryPlanParser._map_operator_type(name)) for name, _ in cases] == cases


class TestSparkErrorRecovery:
    def test_empty_input_returns_none(self, parser):
        assert parser.parse_explain_output("q", "") is None

    def test_physical_header_with_no_ops_returns_none(self, parser):
        assert parser.parse_explain_output("q", "== Physical Plan ==\n") is None

    def test_garbage_input_does_not_raise(self, parser):
        result = parser.parse_explain_output("q", "!@#$ %^&*")
        assert result is None or result.logical_root is not None

    def test_error_sentinel_returns_none(self, parser):
        assert parser.parse_explain_output("q", "Failed to get query plan: connection reset") is None

    def test_none_input_returns_none(self, parser):
        assert parser.parse_explain_output("q", None) is None


class TestSparkRegistration:
    @pytest.mark.parametrize("dialect", ["spark", "databricks"])
    def test_registered_for_dialect(self, dialect):
        assert isinstance(get_parser_for_platform(dialect), SparkQueryPlanParser)


_AGGREGATE = (
    "== Optimized Logical Plan ==\n"
    "Aggregate [o_cust#1L], [o_cust#1L, (sum(o_total#2) * 2.0) AS s#3]\n"
    "+- Relation db.orders[o_cust#1L,o_total#2] parquet\n\n"
    "== Physical Plan ==\n"
    "HashAggregate(keys=[o_cust#1L], functions=[sum(o_total#2)], output=[o_cust#1L, s#3])\n"
    "+- Exchange hashpartitioning(o_cust#1L, 2), ENSURE_REQUIREMENTS, [plan_id=15]\n"
    "   +- HashAggregate(keys=[o_cust#1L], functions=[partial_sum(o_total#2)], output=[o_cust#1L, sum#4])\n"
    "      +- FileScan parquet db.orders[o_cust#1L,o_total#2] DataFilters: []"
)
_TOP_N = (
    "== Physical Plan ==\n"
    "TakeOrderedAndProject(limit=5, orderBy=[o_total#2 ASC NULLS FIRST], output=[o_id#1L,o_total#2])\n"
    "+- FileScan parquet db.orders[o_id#1L,o_total#2] DataFilters: []"
)
_EXPAND = (
    "== Physical Plan ==\n"
    "Expand [[a#1, b#2, 0], [a#1, null, 1]], [a#3, b#4, spark_grouping_id#5L]\n"
    "+- FileScan parquet db.t[a#1,b#2] DataFilters: []"
)
_ANTI_JOIN = (
    "== Physical Plan ==\n"
    "BroadcastHashJoin [o_cust#1L], [c_id#2L], LeftAnti, BuildRight, true, false\n"
    ":- FileScan parquet db.orders[o_cust#1L] DataFilters: []\n"
    "+- BroadcastExchange HashedRelationBroadcastMode(List(input[0, bigint, true]),true), [plan_id=41]\n"
    "   +- FileScan parquet db.customer[c_id#2L] DataFilters: []"
)
_SAMPLE = (
    "== Optimized Logical Plan ==\nSample 0.0, 0.1, false, 7, Bernoulli\n\n"
    "== Physical Plan ==\n*(1) Sample 0.0, 0.1, false, 7\n+- *(1) FileScan parquet db.t[a#1] DataFilters: []"
)
_GENERATE = (
    "== Physical Plan ==\n"
    "*(1) Generate explode(arr#2), [c_id#1L], false, [x#3L]\n"
    "+- *(1) FileScan parquet db.t[c_id#1L,arr#2,arr2#4] DataFilters: []"
)
_RANGE = "== Physical Plan ==\n*(1) Range (0, 10, step=1, splits=1)"
_SELF_JOIN = (
    "== Physical Plan ==\n"
    "Project [c_name#2 AS x#5, c_name#4 AS y#6]\n"
    "+- BroadcastHashJoin [c_id#1L], [c_id#3L], Inner, BuildRight, false, false\n"
    "   :- FileScan parquet db.customer[c_id#1L,c_name#2] DataFilters: []\n"
    "   +- FileScan parquet db.customer[c_id#3L,c_name#4] DataFilters: []"
)
_SUBQUERY = (
    "== Physical Plan ==\n"
    "Filter (exists#3 OR (o_total#1 > Subquery subquery#5, [id=#9]))\n"
    ":  +- Subquery subquery#5, [id=#9]\n"
    "+- BroadcastHashJoin [o_id#2L], [c_id#4L], ExistenceJoin(exists#3), BuildRight, false, false\n"
    "   :- FileScan parquet db.orders[o_total#1,o_id#2L] DataFilters: [dynamicpruningexpression(o_id#2L IN "
    "dynamicpruning#6)], PushedFilters: [GreaterThan(o_total,ScalarSubquery#7)]\n"
    "   +- FileScan parquet db.customer[c_id#4L] DataFilters: []"
)
_LAKESAIL_JOIN = (
    "== Physical Plan ==\n"
    "HashJoinExec: mode=CollectLeft, join_type=Inner, on=[(#0@0, #2@0)], projection=[#1@1]\n"
    "  ProjectionExec: expr=[c_id@0 as #0, c_name@1 as #1]\n"
    "    DataSourceExec: projection=[c_id, c_name]\n"
    "  ProjectionExec: expr=[o_cust@0 as #2]\n"
    "    DataSourceExec: projection=[o_cust]"
)
_VELOX = "== Physical Plan ==\nProjectExecTransformer [a#1L]\n+- BatchScanTransformer db.t[a#1L,b#2L]"


def _fingerprint(parser, text):
    return parser.parse_explain_output("1", text).plan_fingerprint


def test_constructed_printed_step_details_change_the_fingerprint(parser):
    changes = [
        (_AGGREGATE, "* 2.0", "* 3.0"),
        (_AGGREGATE, "output=[o_cust#1L, s#3]", "output=[s#3]"),
        (_TOP_N, "output=[o_id#1L,o_total#2]", "output=[o_id#1L]"),
        (_EXPAND, "[a#1, null, 1]", "[null, b#2, 2]"),
        (_ANTI_JOIN, "true, false", "false, false"),
        (_SAMPLE, "0.1", "0.2"),
        (_SAMPLE, "false, 7", "false, 8"),
        (_GENERATE, "explode(arr#2)", "explode(arr2#4)"),
        (_GENERATE, "false, [x", "true, [x"),
        (_RANGE, "(0, 10", "(0, 20"),
        (_SELF_JOIN, "[c_name#2 AS x#5, c_name#4 AS y#6]", "[c_name#4 AS x#5, c_name#2 AS y#6]"),
        (_SELF_JOIN, "[c_name#2 AS x#5, c_name#4 AS y#6]", "[c_name#4 AS x#5]"),
        (_LAKESAIL_JOIN, "projection=[#1@1]", "projection=[#0@0]"),
        (_VELOX, "[a#1L,b#2L]", "[a#1L]"),
    ]
    for text, old, new in changes:
        assert old in text
        assert _fingerprint(parser, text) != _fingerprint(parser, text.replace(old, new)), (old, new)


def test_constructed_repeats_with_other_generated_ids_match(parser):
    for text in (
        _AGGREGATE,
        _TOP_N,
        _EXPAND,
        _ANTI_JOIN,
        _SAMPLE,
        _GENERATE,
        _RANGE,
        _SELF_JOIN,
        _SUBQUERY,
        _LAKESAIL_JOIN,
        _VELOX,
    ):
        repeat = re.sub(r"#(\d+)", lambda match: f"#{int(match[1]) * 7 + 900}", text)
        repeat = repeat.replace("plan_id=", "plan_id=8").replace("splits=1", "splits=4")
        assert _fingerprint(parser, repeat) == _fingerprint(parser, text), text


def test_constructed_same_named_columns_are_numbered_only_when_they_collide(parser):
    root = parser.parse_explain_output("1", _SELF_JOIN).logical_root

    assert root.projection_expressions == ["c_name#1 AS x", "c_name#2 AS y"]
    assert root.children[0].join_conditions == ["c_id#1 = c_id#2"]
    top = parser.parse_explain_output("1", _TOP_N).logical_root
    assert top.projection_expressions == ["o_id", "o_total"]


def test_constructed_lakesail_projections_are_read_and_keep_same_named_columns_apart(parser):
    text = (
        "== Physical Plan ==\n"
        "FilterExec: #1@1 = EU, projection=[#1@1]\n"
        "  HashJoinExec: mode=CollectLeft, join_type=Inner, on=[(#0@0, #2@0)], projection=[#0@0, #1@1, #3@3]\n"
        "    ProjectionExec: expr=[c_id@0 as #0, c_name@1 as #1]\n"
        "      DataSourceExec: projection=[c_id, c_name]\n"
        "    ProjectionExec: expr=[c_id@0 as #2, c_name@1 as #3]\n"
        "      DataSourceExec: projection=[c_id, c_name]"
    )
    root = parser.parse_explain_output("1", text).logical_root

    assert root.projection_expressions == ["c_name#1"]
    assert _fingerprint(parser, text) != _fingerprint(parser, text.replace("projection=[#1@1]", "projection=[#3@3]"))
    repeat = re.sub(r"#(\d+)", lambda match: f"#{int(match[1]) * 7 + 900}", re.sub(r"@\d+", "@9", text))
    assert _fingerprint(parser, repeat) == _fingerprint(parser, text)


def test_constructed_random_sample_seed_without_chosen_seed_marker_is_not_compared(parser):
    older = _SAMPLE.replace(", Bernoulli", "")

    assert _fingerprint(parser, older) == _fingerprint(parser, older.replace("false, 7", "false, 8"))


def _extended(parsed: str, analyzed: str, optimized: str, physical: str) -> str:
    return (
        f"== Parsed Logical Plan ==\n{parsed}\n\n== Analyzed Logical Plan ==\n{analyzed}\n\n"
        f"== Optimized Logical Plan ==\n{optimized}\n\n== Physical Plan ==\n{physical}"
    )


def _volatile_aggregate(written: str, analyzed: str, folded: str) -> str:
    return _extended(
        f"'Aggregate ['g], ['g, {written} AS v#3]",
        f"Aggregate [g#1L], [g#1L, {analyzed} AS v#3]",
        f"Aggregate [g#1L], [g#1L, {folded} AS v#3]",
        "HashAggregate(keys=[g#1L], functions=[], output=[g#1L, v#3])\n+- FileScan parquet db.t[g#1L] DataFilters: []",
    )


def _volatile_filter(analyzed: str, folded: str) -> str:
    return _extended(
        f"'Filter ('tm < {analyzed})",
        f"Filter (tm#1 < {analyzed})",
        f"Filter (tm#1 < {folded})",
        f"*(1) Filter (tm#1 < {folded})\n+- *(1) FileScan parquet db.t[tm#1] "
        f"DataFilters: [(tm#1 < {folded})], PushedFilters: [LessThan(tm,{folded})]",
    )


def test_constructed_values_spark_folds_or_seeds_on_each_run_match(parser):
    repeats = [
        (
            _volatile_aggregate("'current_timestamp()", "current_timestamp()", "2027-01-02 09:00:00.1"),
            _volatile_aggregate("'current_timestamp()", "current_timestamp()", "2027-01-03 10:11:12.2"),
        ),
        (
            _volatile_aggregate("'rand()", "rand(9051725357742271666)", "rand(9051725357742271666)"),
            _volatile_aggregate("'rand()", "rand(-123456789012)", "rand(-123456789012)"),
        ),
        (
            _volatile_aggregate("'uuid()", "uuid(Some(4568534074306290232))", "uuid(Some(4568534074306290232))"),
            _volatile_aggregate("'uuid()", "uuid(Some(-998534074306290232))", "uuid(Some(-998534074306290232))"),
        ),
        (
            _volatile_filter("current_timestamp()", "2027-01-02 09:00:00.1"),
            _volatile_filter("current_timestamp()", "2027-01-03 10:11:12.2"),
        ),
    ]
    for first, second in repeats:
        assert _fingerprint(parser, first) == _fingerprint(parser, second), first


def test_constructed_chosen_seeds_and_written_times_stay_apart(parser):
    seeded = [_volatile_aggregate(f"'rand({seed})", f"rand({seed})", f"rand({seed})") for seed in (1, 2)]
    written = _volatile_aggregate("2020-05-05", "2020-05-05 00:00:00", "2020-05-05 00:00:00")
    clock = _volatile_aggregate("'current_timestamp()", "current_timestamp()", "2027-01-02 09:00:00.1")
    offsets = [
        _volatile_filter(f"current_timestamp() - INTERVAL '{days}' DAY", "2027-01-01 09:00:00.1") for days in (1, 2)
    ]
    for first, second in (
        seeded,
        (written, clock),
        offsets,
        (_volatile_filter("2020-05-05", "2020-05-05"), offsets[0]),
    ):
        assert _fingerprint(parser, first) != _fingerprint(parser, second), first


def test_constructed_ids_after_any_column_name_are_not_compared(parser):
    text = (
        "== Physical Plan ==\n"
        "TakeOrderedAndProject(limit=3, orderBy=[share %#2 ASC NULLS FIRST], output=[share %#2,q?#3])\n"
        "+- Project [(amount#1 * 2.0) AS share %#2, `a b.c`#4[0] AS q?#3]\n"
        "   +- HashAggregate(keys=[amount#1], functions=[], output=[amount#1, x AS `a b.c`#4])\n"
        "      +- FileScan parquet db.t[amount#1] DataFilters: []"
    )
    repeat = re.sub(r"#(\d+)", lambda match: f"#{int(match[1]) + 900}", text)
    signature = parser.parse_explain_output("1", text).logical_root.get_structural_signature()

    assert not re.search(r"#[234]\b", signature)
    assert _fingerprint(parser, repeat) == _fingerprint(parser, text)
