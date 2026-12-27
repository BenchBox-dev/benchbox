import pytest

from benchbox.core.query_plans.insights import compute_complexity_score
from benchbox.core.results.query_plan_models import (
    JoinType,
    LogicalOperator,
    LogicalOperatorType,
    QueryPlanDAG,
)

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


def _create_scan_operator(table_name: str, op_id: str = "scan_1") -> LogicalOperator:
    return LogicalOperator(
        operator_type=LogicalOperatorType.SCAN,
        operator_id=op_id,
        table_name=table_name,
        children=[],
    )


def _create_join_operator(
    left: LogicalOperator,
    right: LogicalOperator,
    join_type: JoinType = JoinType.INNER,
    join_conditions: list[str] | None = None,
    op_id: str = "join_1",
) -> LogicalOperator:
    return LogicalOperator(
        operator_type=LogicalOperatorType.JOIN,
        operator_id=op_id,
        join_type=join_type,
        join_conditions=join_conditions,
        children=[left, right],
    )


def _create_plan(root: LogicalOperator, query_id: str = "q01") -> QueryPlanDAG:
    return QueryPlanDAG(
        query_id=query_id,
        platform="test",
        logical_root=root,
        raw_explain_output="test",
    )


class TestPlanComplexityScore:
    def test_simple_scan_low_complexity(self) -> None:
        scan = _create_scan_operator("orders")
        plan = _create_plan(scan)

        score = compute_complexity_score(plan)

        assert score.total_operators == 1
        assert score.scan_count == 1
        assert score.join_count == 0
        assert score.complexity_level == "low"
        assert score.overall_score < 20

    def test_join_increases_complexity(self) -> None:
        left = _create_scan_operator("orders", "scan_1")
        right = _create_scan_operator("customers", "scan_2")
        join = _create_join_operator(left, right)
        plan = _create_plan(join)

        score = compute_complexity_score(plan)

        assert score.join_count == 1
        assert score.join_complexity >= 1
        assert score.overall_score > 5

    def test_cross_join_high_complexity(self) -> None:
        left = _create_scan_operator("orders", "scan_1")
        right = _create_scan_operator("customers", "scan_2")
        cross_join = _create_join_operator(left, right, join_type=JoinType.CROSS)
        plan = _create_plan(cross_join)

        score = compute_complexity_score(plan)

        assert score.join_complexity >= 3

    def test_multiple_joins_high_complexity(self) -> None:

        tables = ["t1", "t2", "t3", "t4", "t5", "t6"]
        current = _create_scan_operator(tables[0], "scan_0")

        for i, table in enumerate(tables[1:], 1):
            right = _create_scan_operator(table, f"scan_{i}")
            current = _create_join_operator(current, right, op_id=f"join_{i}")

        plan = _create_plan(current)
        score = compute_complexity_score(plan)

        assert score.join_count == 5
        assert score.complexity_level in ("medium", "high", "very_high")

    def test_aggregation_adds_complexity(self) -> None:
        scan = _create_scan_operator("orders")
        agg = LogicalOperator(
            operator_type=LogicalOperatorType.AGGREGATE,
            operator_id="agg_1",
            children=[scan],
        )
        plan = _create_plan(agg)

        score = compute_complexity_score(plan)

        assert score.aggregation_count == 1
        assert score.overall_score > 5

    def test_deep_tree_adds_complexity(self) -> None:

        current = _create_scan_operator("orders")
        for i in range(10):
            current = LogicalOperator(
                operator_type=LogicalOperatorType.FILTER,
                operator_id=f"filter_{i}",
                children=[current],
            )

        plan = _create_plan(current)
        score = compute_complexity_score(plan)

        assert score.max_tree_depth >= 10
        assert score.filter_count == 10

    def test_to_dict(self) -> None:
        scan = _create_scan_operator("orders")
        plan = _create_plan(scan)
        score = compute_complexity_score(plan)

        result = score.to_dict()

        assert "total_operators" in result
        assert "overall_score" in result
        assert "complexity_level" in result

    def test_empty_plan_root(self) -> None:
        plan = QueryPlanDAG(
            query_id="q01",
            platform="test",
            logical_root=None,
            raw_explain_output="test",
        )

        assert compute_complexity_score(plan).total_operators == 0


class TestComplexityLevels:
    def test_low_complexity_threshold(self) -> None:
        scan = _create_scan_operator("orders")
        plan = _create_plan(scan)
        score = compute_complexity_score(plan)

        assert score.overall_score < 20
        assert score.complexity_level == "low"

    def test_high_complexity_many_operations(self) -> None:

        current = _create_scan_operator("t1", "scan_0")
        for i in range(5):
            right = _create_scan_operator(f"t{i + 2}", f"scan_{i + 1}")
            current = _create_join_operator(current, right, op_id=f"join_{i}")

        current = LogicalOperator(
            operator_type=LogicalOperatorType.AGGREGATE,
            operator_id="agg_1",
            children=[current],
        )

        plan = _create_plan(current)
        score = compute_complexity_score(plan)

        assert score.complexity_level in ("medium", "high", "very_high")
        assert score.overall_score >= 20
