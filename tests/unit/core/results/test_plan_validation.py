from __future__ import annotations

import pytest

from benchbox.core.results.query_plan_models import (
    LogicalOperator,
    LogicalOperatorType,
    QueryPlanDAG,
    validate_plan_tree,
)

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


class TestValidatePlanTree:
    def test_valid_tree_passes_validation(self) -> None:
        root = LogicalOperator(
            operator_type=LogicalOperatorType.PROJECT,
            operator_id="project_1",
            children=[
                LogicalOperator(
                    operator_type=LogicalOperatorType.SCAN,
                    operator_id="scan_1",
                    table_name="orders",
                )
            ],
        )

        errors = validate_plan_tree(root)

        assert errors == []

    def test_detects_duplicate_operator_ids(self) -> None:
        root = LogicalOperator(
            operator_type=LogicalOperatorType.PROJECT,
            operator_id="op_1",
            children=[
                LogicalOperator(
                    operator_type=LogicalOperatorType.SCAN,
                    operator_id="op_1",
                )
            ],
        )

        errors = validate_plan_tree(root)

        assert len(errors) == 1
        assert "Duplicate operator_id" in errors[0]

    def test_detects_empty_operator_type(self) -> None:
        root = LogicalOperator(
            operator_type="",
            operator_id="op_1",
        )

        errors = validate_plan_tree(root)

        assert len(errors) == 1
        assert "Missing operator_type" in errors[0]

    def test_single_operator_tree_is_valid(self) -> None:
        root = LogicalOperator(
            operator_type=LogicalOperatorType.SCAN,
            operator_id="scan_1",
            table_name="test",
        )

        errors = validate_plan_tree(root)

        assert errors == []

    def test_deep_tree_is_valid(self) -> None:

        current = LogicalOperator(
            operator_type=LogicalOperatorType.SCAN,
            operator_id="scan_1",
        )
        for i in range(10):
            current = LogicalOperator(
                operator_type=LogicalOperatorType.FILTER,
                operator_id=f"filter_{i}",
                children=[current],
            )

        errors = validate_plan_tree(current)

        assert errors == []

    def test_tree_with_multiple_children_is_valid(self) -> None:
        root = LogicalOperator(
            operator_type=LogicalOperatorType.JOIN,
            operator_id="join_1",
            children=[
                LogicalOperator(
                    operator_type=LogicalOperatorType.SCAN,
                    operator_id="scan_1",
                ),
                LogicalOperator(
                    operator_type=LogicalOperatorType.SCAN,
                    operator_id="scan_2",
                ),
            ],
        )

        errors = validate_plan_tree(root)

        assert errors == []


class TestFingerprintVerification:
    def test_unmodified_plan_passes_verification(self) -> None:
        plan = QueryPlanDAG(
            query_id="q01",
            platform="test",
            logical_root=LogicalOperator(
                operator_type=LogicalOperatorType.SCAN,
                operator_id="scan_1",
            ),
        )

        assert plan.verify_fingerprint() is True

    def test_modified_plan_fails_verification(self) -> None:
        plan = QueryPlanDAG(
            query_id="q01",
            platform="test",
            logical_root=LogicalOperator(
                operator_type=LogicalOperatorType.SCAN,
                operator_id="scan_1",
            ),
        )

        plan.logical_root.table_name = "new_table"

        assert plan.verify_fingerprint() is False

    def test_refresh_fingerprint_updates_correctly(self) -> None:
        plan = QueryPlanDAG(
            query_id="q01",
            platform="test",
            logical_root=LogicalOperator(
                operator_type=LogicalOperatorType.SCAN,
                operator_id="scan_1",
            ),
        )

        plan.logical_root.table_name = "new_table"
        assert plan.verify_fingerprint() is False

        plan.refresh_fingerprint()
        assert plan.verify_fingerprint() is True

    def test_deserialized_plan_passes_verification(self) -> None:
        original = QueryPlanDAG(
            query_id="q01",
            platform="test",
            logical_root=LogicalOperator(
                operator_type=LogicalOperatorType.PROJECT,
                operator_id="project_1",
                children=[
                    LogicalOperator(
                        operator_type=LogicalOperatorType.SCAN,
                        operator_id="scan_1",
                    )
                ],
            ),
        )

        json_str = original.to_json()
        restored = QueryPlanDAG.from_json(json_str)

        assert restored.verify_fingerprint() is True
        assert restored.plan_fingerprint == original.plan_fingerprint
