from pathlib import Path

import pytest

from benchbox.core.query_plans.comparison import compare_query_plans
from benchbox.core.query_plans.parsers.clickhouse import ClickHouseQueryPlanParser
from benchbox.core.query_plans.parsers.registry import get_parser_for_platform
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
    return ClickHouseQueryPlanParser()


class TestClickHouseExplainPlan:
    def test_parses_plan_to_valid_dag(self, parser):
        dag = parser.parse_explain_output("q1", _load("clickhouse_explain_plan_sample.txt"))
        assert dag is not None
        assert dag.logical_root is not None
        assert dag.plan_fingerprint is not None
        assert dag.platform == "clickhouse"

    def test_plan_tree_operator_types_and_tables(self, parser):
        dag = parser.parse_explain_output("q2", _load("clickhouse_explain_plan_sample.txt"))
        nodes = _collect(dag.logical_root)
        types = [n.operator_type for n in nodes]
        assert dag.logical_root.operator_type == LogicalOperatorType.PROJECT
        for expected in (
            LogicalOperatorType.SORT,
            LogicalOperatorType.AGGREGATE,
            LogicalOperatorType.FILTER,
            LogicalOperatorType.JOIN,
        ):
            assert expected in types, f"{expected} missing from plan"
        assert types.count(LogicalOperatorType.SCAN) == 2
        tables = {n.table_name for n in nodes if n.table_name}
        assert tables == {"default.lineitem", "default.orders"}

    def test_pipeline_output_parses_without_error(self, parser):
        dag = parser.parse_explain_output("q3", _load("clickhouse_explain_pipeline_sample.txt"))
        assert dag is not None
        types = [n.operator_type for n in _collect(dag.logical_root)]
        assert LogicalOperatorType.SCAN in types


CAPTURED_PROJECTION = """Expression ((Project names + Projection))
Actions: INPUT : 0 -> sum(__table1.v) Int64 : 0
         INPUT : 1 -> __table1.k Int64 : 1
         COLUMN Const(UInt8) -> 2_UInt8 UInt8 : 2
         ALIAS __table1.k :: 1 -> k Int64 : 3
         FUNCTION multiply(sum(__table1.v) :: 0, 2_UInt8 :: 2) -> multiply(sum(__table1.v), 2_UInt8) Int64 : 1
         ALIAS multiply(sum(__table1.v), 2_UInt8) :: 1 -> x Int64 : 2
Positions: 3 2
  Aggregating
  Keys: __table1.k
  Aggregates:
      sum(__table1.v)
        Function: sum(Int64) → Int64
        Arguments: __table1.v
  Skip merging: 0
    Expression ((Before GROUP BY + Change column names to column identifiers))
    Actions: INPUT : 0 -> k Int64 : 0
             INPUT : 1 -> v Int64 : 1
             ALIAS k :: 0 -> __table1.k Int64 : 2
             ALIAS v :: 1 -> __table1.v Int64 : 0
    Positions: 2 0
      ReadFromMergeTree (d.t)
      ReadType: Default
      Parts: 1
      Granules: 1
"""


class TestClickHouseProjections:
    def test_changed_columns_and_calculations_are_reported(self, parser):
        original = parser.parse_explain_output("q", CAPTURED_PROJECTION)
        for old, new in (
            ("2_UInt8", "3_UInt8"),
            ("multiply", "divide"),
            ("ALIAS __table1.k :: 1 -> k", "ALIAS __table1.g :: 1 -> g"),
            ("-> x Int64", "-> y Int64"),
            ("ALIAS v :: 1", "ALIAS id :: 1"),
        ):
            changed = parser.parse_explain_output("q", CAPTURED_PROJECTION.replace(old, new))
            result = compare_query_plans(original, changed)
            assert result.comparable, new
            assert not result.plans_identical, new
            assert result.similarity.property_mismatches == 1, new

    def test_slots_parts_and_runtime_filter_ids_do_not_matter(self, parser):
        text = CAPTURED_PROJECTION.replace("k Int64 : 3", "_runtime_filter_12 Int64 : 3")
        original = parser.parse_explain_output("q", text)
        rerun = text.replace(":: 1 ->", ":: 7 ->").replace("Parts: 1", "Parts: 4").replace("filter_12", "filter_98")
        assert compare_query_plans(original, parser.parse_explain_output("q", rerun)).plans_identical

    def test_only_a_literal_change_keeps_the_literal_tolerant_signature(self, parser):
        def signature(text):
            root = parser.parse_explain_output("q", text).logical_root
            return root.get_structural_signature(normalize_literals=True)

        constant = "         COLUMN Const(UInt8) -> 2_UInt8 UInt8 : 2\n"
        extra = constant + "         COLUMN Const(UInt8) -> 7_UInt8 UInt8 : 5\n"
        assert signature(CAPTURED_PROJECTION.replace(constant, extra)) == signature(CAPTURED_PROJECTION)
        for literal in (
            "300_UInt16",
            "0.25_Float64",
            "100._Float64",
            "-3._Float32",
            "1e-7_Float64",
            "9131_Date",
            "-5_Decimal(15, 2)",
        ):
            changed = CAPTURED_PROJECTION.replace("2_UInt8", literal)
            assert signature(changed) == signature(CAPTURED_PROJECTION), literal
        assert signature(CAPTURED_PROJECTION.replace("multiply", "divide")) != signature(CAPTURED_PROJECTION)


class TestClickHouseOperatorNormalization:
    def test_map_operator_type(self):
        cases = [
            ("ReadFromMergeTree", LogicalOperatorType.SCAN),
            ("ReadFromMemoryStorage", LogicalOperatorType.SCAN),
            ("ReadFromPreparedSource", LogicalOperatorType.SCAN),
            ("Aggregating", LogicalOperatorType.AGGREGATE),
            ("MergingAggregated", LogicalOperatorType.AGGREGATE),
            ("Filter", LogicalOperatorType.FILTER),
            ("Join", LogicalOperatorType.JOIN),
            ("Sorting", LogicalOperatorType.SORT),
            ("MergeSorting", LogicalOperatorType.SORT),
            ("MergingSorted", LogicalOperatorType.SORT),
            ("MergingSortedTransform", LogicalOperatorType.SORT),
            ("ArrayJoin", LogicalOperatorType.OTHER),
            ("Limit", LogicalOperatorType.LIMIT),
            ("LimitBy", LogicalOperatorType.LIMIT),
            ("Offset", LogicalOperatorType.LIMIT),
            ("Expression", LogicalOperatorType.PROJECT),
            ("Union", LogicalOperatorType.UNION),
            ("Window", LogicalOperatorType.WINDOW),
            ("Distinct", LogicalOperatorType.OTHER),
        ]
        assert [(name, ClickHouseQueryPlanParser._map_operator_type(name)) for name, _ in cases] == cases

    def test_extract_table(self):
        cases = [
            ("default.lineitem", "default.lineitem"),
            ("default.lineitem (columns: a, b)", "default.lineitem"),
            ("lineitem", "lineitem"),
            ("Sorting for ORDER BY", None),
            ("WHERE x > 1", None),
            ("", None),
        ]
        assert [(details, ClickHouseQueryPlanParser._extract_table(details)) for details, _ in cases] == cases


class TestClickHouseErrorRecovery:
    def test_empty_input_returns_none(self, parser):
        assert parser.parse_explain_output("q", "") is None
        assert parser.parse_explain_output("q", "   \n  ") is None

    def test_garbage_input_does_not_raise(self, parser):

        result = parser.parse_explain_output("q", "!@#$ %^&*")
        assert result is None or result.logical_root is not None


class TestClickHouseRegistration:
    def test_registered_for_clickhouse(self):
        assert isinstance(get_parser_for_platform("clickhouse"), ClickHouseQueryPlanParser)
