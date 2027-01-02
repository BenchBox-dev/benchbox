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
