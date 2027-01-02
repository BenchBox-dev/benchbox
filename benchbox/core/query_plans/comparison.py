from __future__ import annotations

import logging
import math
from collections import Counter, deque
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from typing import Any

from benchbox.core.results.loader import iter_query_results
from benchbox.core.results.normalizer import NormalizedQuery, is_failed_query_status, representative_query_times
from benchbox.core.results.query_plan_models import (
    LogicalOperator,
    LogicalOperatorType,
    QueryPlanDAG,
    get_join_type_str,
    get_operator_type_str,
    is_operator_type_match,
    reads_no_table,
    scan_rows,
)
from benchbox.core.results.query_workload_policy import (
    find_results_query_revision_transitions,
    match_query_transition,
)

logger = logging.getLogger(__name__)

_ROWS_READ_PLATFORMS = ("duckdb", "postgresql")
_BITMAP_INDEX_OPERATORS = ("BitmapAnd", "BitmapOr", "Bitmap Index Scan")


@dataclass
class OperatorDiff:
    operator_id_left: str
    operator_id_right: str
    diff_type: str
    differences: dict[str, Any] = field(default_factory=dict)


@dataclass
class SimilarityScore:
    overall_similarity: float
    structural_similarity: float
    operator_similarity: float
    property_similarity: float

    total_operators_left: int
    total_operators_right: int
    matching_operators: int
    type_mismatches: int
    property_mismatches: int
    structure_mismatches: int


@dataclass(frozen=True)
class AccessPathDifference:
    table: str
    baseline: str
    current: str


@dataclass(frozen=True)
class RowsRead:
    baseline: int
    current: int
    approximate: bool


@dataclass
class PlanComparison:
    plan_left: QueryPlanDAG
    plan_right: QueryPlanDAG

    plans_identical: bool
    fingerprints_match: bool

    similarity: SimilarityScore

    operator_diffs: list[OperatorDiff] = field(default_factory=list)

    summary: str = ""

    comparable: bool = True

    access_path_differences: list[AccessPathDifference] = field(default_factory=list)

    rows_read: RowsRead | None = None


def _compare_fields(left: LogicalOperator, right: LogicalOperator) -> dict[str, Any]:
    diffs: dict[str, Any] = {}
    if left.join_type != right.join_type:
        diffs["join_type"] = {
            "left": get_join_type_str(left.join_type) if left.join_type else None,
            "right": get_join_type_str(right.join_type) if right.join_type else None,
        }
    for attr in ("join_conditions", "filter_expressions", "aggregation_functions"):
        left_vals = Counter(getattr(left, attr) or [])
        right_vals = Counter(getattr(right, attr) or [])
        if left_vals != right_vals:
            diffs[attr] = {
                "left_only": sorted((left_vals - right_vals).elements()),
                "right_only": sorted((right_vals - left_vals).elements()),
            }
    for attr in (
        "unrecognized_step",
        "table_name",
        "group_by_keys",
        "sort_keys",
        "projection_expressions",
        "limit_count",
        "offset_count",
    ):
        left_val = getattr(left, attr)
        right_val = getattr(right, attr)
        if left_val != right_val and not (left_val in (None, "", []) and right_val in (None, "", [])):
            diffs[attr] = {"left": left_val, "right": right_val}
    return diffs


def _index_names(node: LogicalOperator) -> list[str]:
    names: list[str] = []
    pending = [node]
    while pending:
        current = pending.pop()
        if current.physical_operator and (name := current.physical_operator.properties.get("index_name")):
            names.append(name)
        pending.extend(
            child
            for child in current.children or []
            if child.physical_operator and child.physical_operator.operator_type in _BITMAP_INDEX_OPERATORS
        )
    return sorted(names)


def _scan_type(node: LogicalOperator) -> str | None:
    physical = node.physical_operator
    if node.operator_type != LogicalOperatorType.SCAN or not node.table_name or not physical:
        return None
    if physical.operator_type and (names := _index_names(node)):
        return f"{physical.operator_type} using index {', '.join(names)}"
    return physical.operator_type or None


def _access_path_differences(plan_left: QueryPlanDAG, plan_right: QueryPlanDAG) -> list[AccessPathDifference]:
    if not (isinstance(plan_left, QueryPlanDAG) and isinstance(plan_right, QueryPlanDAG)):
        return []
    if plan_left.platform != plan_right.platform:
        return []
    differences: list[AccessPathDifference] = []
    pending = [(plan_left.logical_root, plan_right.logical_root)]
    while pending:
        left, right = pending.pop()
        before, after = _scan_type(left), _scan_type(right)
        if before and after and before != after:
            differences.append(AccessPathDifference(table=left.table_name, baseline=before, current=after))
        pending.extend(reversed(list(zip(left.children or [], right.children or []))))
    return differences


def _scan_rows_read(node: LogicalOperator) -> int | None:
    physical = node.physical_operator
    if not physical or physical.operator_type == "Sample Scan":
        return None
    return scan_rows(physical.properties)


def _plan_rows_read(plan: QueryPlanDAG) -> int | None:
    if getattr(plan, "truncated_at_depth", None) is not None:
        return None
    scans: list[int] = []
    pending = [plan.logical_root]
    while pending:
        node = pending.pop()
        pending.extend(node.children or [])
        physical = node.physical_operator
        if physical and physical.operator_type.startswith("Custom Scan"):
            return None
        reads_rows = node.table_name or (physical and "rows_scanned" in physical.properties)
        if node.operator_type != LogicalOperatorType.SCAN or not reads_rows:
            continue
        rows = _scan_rows_read(node)
        if rows is None:
            return None
        scans.append(rows)
    if scans:
        return sum(scans)
    return 0 if reads_no_table(plan) else None


def _rows_read(plan_left: QueryPlanDAG, plan_right: QueryPlanDAG) -> RowsRead | None:
    if not (isinstance(plan_left, QueryPlanDAG) and isinstance(plan_right, QueryPlanDAG)):
        return None
    platform = plan_left.platform
    if platform != plan_right.platform or platform not in _ROWS_READ_PLATFORMS:
        return None
    baseline, current = _plan_rows_read(plan_left), _plan_rows_read(plan_right)
    if baseline is None or current is None:
        return None
    return RowsRead(baseline=baseline, current=current, approximate=platform == "postgresql")


def results_report_rows_read(baseline_results: Any, current_results: Any) -> bool:
    engine = _engine_name(baseline_results)
    return engine == _engine_name(current_results) and engine in _ROWS_READ_PLATFORMS


def scan_information(source: PlanComparison | QueryPlanChange) -> dict[str, Any]:
    information: dict[str, Any] = {}
    if differences := getattr(source, "access_path_differences", None):
        information["access_path_differences"] = [asdict(item) for item in differences]
    if rows := getattr(source, "rows_read", None):
        information["rows_read"] = asdict(rows)
    return information


def scan_information_lines(query_id: str, information: Mapping[str, Any]) -> list[str]:
    lines = [
        f"{query_id}: access path differs on {item['table']}: "
        f"{item['baseline']} (baseline) vs {item['current']} (current)"
        for item in information.get("access_path_differences", ())
    ]
    if rows := information.get("rows_read"):
        qualifier = "approximately " if rows["approximate"] else ""
        lines.append(
            f"{query_id}: rows read by scans: {qualifier}{rows['baseline']:,} (baseline), "
            f"{qualifier}{rows['current']:,} (current)"
        )
    return lines


def format_similarity(similarity: float, places: int = 1) -> str:
    text = f"{similarity:.{places}%}"
    if similarity < 1.0 and text == f"{1.0:.{places}%}":
        return f"{1.0 - 10 ** -(places + 2):.{places}%}"
    return text


def _truncation_caveat(plan_left: QueryPlanDAG, plan_right: QueryPlanDAG) -> OperatorDiff | None:
    cuts = [
        depth
        for depth in (
            getattr(plan_left, "truncated_at_depth", None),
            getattr(plan_right, "truncated_at_depth", None),
        )
        if depth is not None
    ]
    if not cuts:
        return None
    left_fp = plan_left.plan_fingerprint
    right_fp = plan_right.plan_fingerprint
    if not left_fp or not right_fp or left_fp == right_fp:
        return None
    return OperatorDiff(
        operator_id_left=_root_operator_id(plan_left),
        operator_id_right=_root_operator_id(plan_right),
        diff_type="structure_mismatch",
        differences={
            "reason": (
                f"persisted plans depth-truncated at depth {min(cuts)} with "
                "differing full-tree fingerprints: the full plans differed "
                "below the truncation cut"
            ),
        },
    )


def _missing_nested_plan(node: LogicalOperator) -> bool:
    physical = node.physical_operator
    if physical and physical.nested_plan_omitted:
        return True
    return any(_missing_nested_plan(child) for child in node.children)


def _missing_clickhouse_actions(root: LogicalOperator) -> bool:
    if root.properties.get("clickhouse_actions_present"):
        return False
    pending = [root]
    needs_actions = False
    while pending:
        node = pending.pop()
        if (
            node.filter_expressions
            or node.join_type
            or node.join_conditions
            or node.group_by_keys
            or node.aggregation_functions
            or node.projection_expressions
            or node.sort_keys
            or node.limit_count is not None
            or node.offset_count is not None
        ):
            return False
        if node.operator_type in {"Project", "Filter", "Join", "Aggregate", "Window", "Sort", "Limit"}:
            needs_actions = True
        pending.extend(node.children)
    return needs_actions


def is_synapse_summary(platform: str) -> bool:
    return platform.lower().replace("-", "_").replace(" ", "_") in {"synapse", "azure_synapse"}


def incomplete_plan_reason(plan: QueryPlanDAG) -> str | None:
    if not isinstance(plan, QueryPlanDAG) or not plan.logical_root:
        return None
    if plan.logical_root.properties.get("spark_filters_truncated"):
        return "Plans are not comparable: Spark truncated scan filters; recapture with a larger metadata limit"
    if plan.logical_root.properties.get("spark_fields_truncated"):
        return "Plans are not comparable: Spark truncated a field list; increase spark.sql.debug.maxToStringFields"
    platform = plan.platform.lower().replace("-", "_")
    if is_synapse_summary(platform):
        return "Plans are not comparable: Synapse distributed operations omit local query steps and expressions"
    if platform.partition("_")[0] == "clickhouse" and _missing_clickhouse_actions(plan.logical_root):
        return "Plans are not comparable: ClickHouse omitted action details; recapture with EXPLAIN PLAN actions=1"
    if platform in {
        "postgresql",
        "postgres",
        "pg_duckdb",
        "pg_mooncake",
        "citus",
        "paradedb",
        "timescaledb",
    } and _missing_nested_plan(plan.logical_root):
        return "Plans are not comparable: a PostgreSQL custom scan may omit nested execution steps"
    return None


def _not_comparable_reason(plan_left: QueryPlanDAG, plan_right: QueryPlanDAG) -> str | None:
    left = getattr(plan_left, "fingerprint_version", None)
    right = getattr(plan_right, "fingerprint_version", None)
    if left != right:
        return (
            f"Plans are not comparable: fingerprint version {left} vs {right}; "
            "capture both runs with the same BenchBox version"
        )
    return incomplete_plan_reason(plan_left) or incomplete_plan_reason(plan_right)


def _root_operator_id(plan: QueryPlanDAG) -> str:
    root = plan.logical_root
    return root.operator_id if root is not None else "missing"


class QueryPlanComparator:
    def compare_plans(
        self,
        plan_left: QueryPlanDAG,
        plan_right: QueryPlanDAG,
    ) -> PlanComparison:
        if reason := _not_comparable_reason(plan_left, plan_right):
            return self._create_incomparable_comparison(plan_left, plan_right, reason)

        left_trusted = plan_left.is_fingerprint_trusted()
        right_trusted = plan_right.is_fingerprint_trusted()

        fingerprints_match = False
        if left_trusted and right_trusted:
            fingerprints_match = (
                plan_left.plan_fingerprint == plan_right.plan_fingerprint
                if plan_left.plan_fingerprint and plan_right.plan_fingerprint
                else False
            )

            if fingerprints_match:
                return self._create_identical_comparison(plan_left, plan_right)
        else:
            if not left_trusted:
                logger.debug(
                    f"Plan {plan_left.query_id} has untrusted fingerprint "
                    f"(integrity={plan_left.fingerprint_integrity}), using full comparison"
                )
            if not right_trusted:
                logger.debug(
                    f"Plan {plan_right.query_id} has untrusted fingerprint "
                    f"(integrity={plan_right.fingerprint_integrity}), using full comparison"
                )

        operator_diffs = self._compare_operator_trees(
            plan_left.logical_root,
            plan_right.logical_root,
        )

        truncation_diff = _truncation_caveat(plan_left, plan_right)
        if truncation_diff is not None:
            operator_diffs.append(truncation_diff)

        similarity = self._calculate_similarity(
            plan_left.logical_root,
            plan_right.logical_root,
            operator_diffs,
        )

        summary = self._generate_summary(similarity, operator_diffs)

        return PlanComparison(
            plan_left=plan_left,
            plan_right=plan_right,
            plans_identical=False,
            fingerprints_match=fingerprints_match,
            similarity=similarity,
            operator_diffs=operator_diffs,
            summary=summary,
            rows_read=_rows_read(plan_left, plan_right),
        )

    def _create_incomparable_comparison(
        self,
        plan_left: QueryPlanDAG,
        plan_right: QueryPlanDAG,
        reason: str,
    ) -> PlanComparison:
        similarity = SimilarityScore(
            overall_similarity=0.0,
            structural_similarity=0.0,
            operator_similarity=0.0,
            property_similarity=0.0,
            total_operators_left=self._count_operators(plan_left.logical_root),
            total_operators_right=self._count_operators(plan_right.logical_root),
            matching_operators=0,
            type_mismatches=0,
            property_mismatches=0,
            structure_mismatches=0,
        )

        return PlanComparison(
            plan_left=plan_left,
            plan_right=plan_right,
            plans_identical=False,
            fingerprints_match=False,
            similarity=similarity,
            summary=reason,
            comparable=False,
        )

    def _create_identical_comparison(
        self,
        plan_left: QueryPlanDAG,
        plan_right: QueryPlanDAG,
    ) -> PlanComparison:
        total_ops = self._count_operators(plan_left.logical_root)

        similarity = SimilarityScore(
            overall_similarity=1.0,
            structural_similarity=1.0,
            operator_similarity=1.0,
            property_similarity=1.0,
            total_operators_left=total_ops,
            total_operators_right=total_ops,
            matching_operators=total_ops,
            type_mismatches=0,
            property_mismatches=0,
            structure_mismatches=0,
        )

        return PlanComparison(
            plan_left=plan_left,
            plan_right=plan_right,
            plans_identical=True,
            fingerprints_match=True,
            similarity=similarity,
            operator_diffs=[],
            summary="Plans are identical (fingerprints match)",
            access_path_differences=_access_path_differences(plan_left, plan_right),
            rows_read=_rows_read(plan_left, plan_right),
        )

    def _compare_operator_trees(
        self,
        left: LogicalOperator,
        right: LogicalOperator,
    ) -> list[OperatorDiff]:
        diffs: list[OperatorDiff] = []

        queue: deque[tuple[LogicalOperator | None, LogicalOperator | None]] = deque([(left, right)])

        while queue:
            op_left, op_right = queue.popleft()

            if op_left is None and op_right is None:
                continue

            if op_left is None or op_right is None:
                diffs.append(
                    OperatorDiff(
                        operator_id_left=op_left.operator_id if op_left else "MISSING",
                        operator_id_right=op_right.operator_id if op_right else "MISSING",
                        diff_type="structure_mismatch",
                        differences={"reason": "One tree has operator, other doesn't"},
                    )
                )
                continue

            if not is_operator_type_match(op_left.operator_type, op_right.operator_type):
                diffs.append(
                    OperatorDiff(
                        operator_id_left=op_left.operator_id,
                        operator_id_right=op_right.operator_id,
                        diff_type="type_mismatch",
                        differences={
                            "left_type": get_operator_type_str(op_left.operator_type),
                            "right_type": get_operator_type_str(op_right.operator_type),
                        },
                    )
                )
            else:
                property_diffs = self._compare_operator_properties(op_left, op_right)
                if property_diffs:
                    diffs.append(
                        OperatorDiff(
                            operator_id_left=op_left.operator_id,
                            operator_id_right=op_right.operator_id,
                            diff_type="property_mismatch",
                            differences=property_diffs,
                        )
                    )
                else:
                    diffs.append(
                        OperatorDiff(
                            operator_id_left=op_left.operator_id,
                            operator_id_right=op_right.operator_id,
                            diff_type="match",
                            differences={},
                        )
                    )

            left_children = op_left.children or []
            right_children = op_right.children or []

            if len(left_children) != len(right_children):
                diffs.append(
                    OperatorDiff(
                        operator_id_left=op_left.operator_id,
                        operator_id_right=op_right.operator_id,
                        diff_type="structure_mismatch",
                        differences={
                            "left_children": len(left_children),
                            "right_children": len(right_children),
                        },
                    )
                )

            max_children = max(len(left_children), len(right_children))
            for i in range(max_children):
                left_child = left_children[i] if i < len(left_children) else None
                right_child = right_children[i] if i < len(right_children) else None
                queue.append((left_child, right_child))

        return diffs

    def _compare_operator_properties(
        self,
        left: LogicalOperator,
        right: LogicalOperator,
    ) -> dict[str, Any]:
        diffs = _compare_fields(left, right)

        left_props = left.properties or {}
        right_props = right.properties or {}

        for key in set(left_props.keys()) | set(right_props.keys()):
            if left_props.get(key) != right_props.get(key):
                if "properties" not in diffs:
                    diffs["properties"] = {}
                diffs["properties"][key] = {
                    "left": left_props.get(key),
                    "right": right_props.get(key),
                }

        return diffs

    def _calculate_similarity(
        self,
        left: LogicalOperator,
        right: LogicalOperator,
        diffs: list[OperatorDiff],
    ) -> SimilarityScore:
        total_left = self._count_operators(left)
        total_right = self._count_operators(right)

        matches = sum(1 for d in diffs if d.diff_type == "match")
        type_mismatches = sum(1 for d in diffs if d.diff_type == "type_mismatch")
        property_mismatches = sum(1 for d in diffs if d.diff_type == "property_mismatch")
        structure_mismatches = sum(1 for d in diffs if d.diff_type == "structure_mismatch")

        total_comparisons = max(total_left, total_right)

        structural_similarity = 1.0 - (structure_mismatches / total_comparisons) if total_comparisons > 0 else 1.0

        operator_similarity = (matches + property_mismatches) / total_comparisons if total_comparisons > 0 else 1.0

        operators_with_same_type = matches + property_mismatches
        property_similarity = matches / operators_with_same_type if operators_with_same_type > 0 else 1.0

        overall_similarity = 0.4 * structural_similarity + 0.4 * operator_similarity + 0.2 * property_similarity

        return SimilarityScore(
            overall_similarity=overall_similarity,
            structural_similarity=structural_similarity,
            operator_similarity=operator_similarity,
            property_similarity=property_similarity,
            total_operators_left=total_left,
            total_operators_right=total_right,
            matching_operators=matches,
            type_mismatches=type_mismatches,
            property_mismatches=property_mismatches,
            structure_mismatches=structure_mismatches,
        )

    def _count_operators(self, operator: LogicalOperator) -> int:
        count = 1
        if operator.children:
            for child in operator.children:
                count += self._count_operators(child)
        return count

    def _generate_summary(
        self,
        similarity: SimilarityScore,
        diffs: list[OperatorDiff],
    ) -> str:
        if similarity.overall_similarity >= 0.95:
            level = "nearly identical"
        elif similarity.overall_similarity >= 0.75:
            level = "very similar"
        elif similarity.overall_similarity >= 0.50:
            level = "somewhat similar"
        else:
            level = "significantly different"

        summary_parts = [
            f"Plans are {level} ({format_similarity(similarity.overall_similarity)} similarity)",
        ]

        if similarity.type_mismatches > 0:
            summary_parts.append(f"{similarity.type_mismatches} operator type mismatches")

        if similarity.property_mismatches > 0:
            summary_parts.append(f"{similarity.property_mismatches} property differences")

        if similarity.structure_mismatches > 0:
            summary_parts.append(f"{similarity.structure_mismatches} structural differences")

        return "; ".join(summary_parts)


def compare_query_plans(
    plan_left: QueryPlanDAG,
    plan_right: QueryPlanDAG,
) -> PlanComparison:
    comparator = QueryPlanComparator()
    return comparator.compare_plans(plan_left, plan_right)


@dataclass
class QueryPlanChange:
    query_id: str
    change_type: str
    similarity: float | None
    details: str
    type_mismatches: int = 0
    property_mismatches: int = 0
    structure_mismatches: int = 0
    access_path_differences: list[AccessPathDifference] = field(default_factory=list)
    rows_read: RowsRead | None = None


@dataclass
class PerformanceCorrelation:
    query_id: str
    plan_changed: bool
    baseline_time_ms: float | None
    current_time_ms: float | None
    perf_change_pct: float | None
    is_regression: bool


ENGINES_DIFFER_WARNING = (
    "These results come from different engines. Their plans always differ, so a difference is not a regression."
)


@dataclass
class PlanComparisonSummary:
    baseline_run_id: str
    current_run_id: str
    plans_compared: int
    plans_unchanged: int
    plans_changed: int
    structural_differences: list[QueryPlanChange]
    performance_correlations: list[PerformanceCorrelation]
    engines_differ: bool = False
    plans_not_comparable: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "baseline_run_id": self.baseline_run_id,
            "current_run_id": self.current_run_id,
            "plans_compared": self.plans_compared,
            "plans_unchanged": self.plans_unchanged,
            "plans_changed": self.plans_changed,
            "engines_differ": self.engines_differ,
            "plans_not_comparable": self.plans_not_comparable,
            "structural_differences": [
                {
                    "query_id": d.query_id,
                    "change_type": d.change_type,
                    "similarity": d.similarity,
                    "details": d.details,
                    **scan_information(d),
                }
                for d in self.structural_differences
            ],
            "performance_correlations": [
                {
                    "query_id": c.query_id,
                    "plan_changed": c.plan_changed,
                    "baseline_time_ms": c.baseline_time_ms,
                    "current_time_ms": c.current_time_ms,
                    "perf_change_pct": c.perf_change_pct,
                    "is_regression": c.is_regression,
                }
                for c in self.performance_correlations
            ],
        }


def build_execution_map(results: Any) -> dict[str, Any]:
    execution_map: dict[str, Any] = {}
    for execution in iter_query_results(results):
        query_id = execution.get("query_id")
        if query_id is None:
            continue
        existing = execution_map.get(query_id)
        if existing is None or (existing.get("query_plan") is None and execution.get("query_plan") is not None):
            execution_map[query_id] = execution
    return execution_map


def _query_times(results: Any) -> dict[str, float]:
    queries = [
        NormalizedQuery(
            query_id=row["query_id"],
            execution_time_ms=row.get("execution_time_ms"),
            status=row.get("status") or "UNKNOWN",
            run_type=row.get("run_type"),
            test_type=row.get("test_type"),
        )
        for row in iter_query_results(results)
        if row.get("query_id") is not None
    ]
    failed = {query.query_id for query in queries if is_failed_query_status(query.status)}
    times = representative_query_times(query for query in queries if query.query_id not in failed)
    return {query_id: time for query_id, time in times.items() if math.isfinite(time) and time > 0}


def _eligible_query_times(baseline_results: Any, current_results: Any) -> tuple[dict[str, float], dict[str, float]]:
    transitions = find_results_query_revision_transitions([baseline_results, current_results])
    benchmark_id = getattr(baseline_results, "benchmark_id", None) or getattr(baseline_results, "benchmark_name", None)
    baseline_times, current_times = (
        {
            query_id: time
            for query_id, time in _query_times(results).items()
            if match_query_transition(transitions, benchmark_id, query_id) is None
        }
        for results in (baseline_results, current_results)
    )
    return baseline_times, current_times


def _engine_name(results: Any) -> str:
    return str(getattr(results, "platform", None) or "").strip().lower()


def _plan_change(
    query_id: str, baseline_plan: Any, current_plan: Any, comparator: QueryPlanComparator
) -> QueryPlanChange:
    unchanged = QueryPlanChange(
        query_id=query_id, change_type="unchanged", similarity=1.0, details="Plans are identical"
    )
    baseline_fp = getattr(baseline_plan, "plan_fingerprint", None)
    current_fp = getattr(current_plan, "plan_fingerprint", None)
    fingerprints_comparable = (
        bool(baseline_fp)
        and bool(current_fp)
        and baseline_plan.is_fingerprint_trusted()
        and current_plan.is_fingerprint_trusted()
    )
    if fingerprints_comparable and baseline_fp == current_fp:
        unchanged.access_path_differences = _access_path_differences(baseline_plan, current_plan)
        return unchanged

    comparison = comparator.compare_plans(baseline_plan, current_plan)
    similarity = comparison.similarity
    if similarity.structure_mismatches > 0:
        change_type = "structure_change"
    elif similarity.type_mismatches > 0:
        change_type = "type_change"
    elif similarity.property_mismatches > 0 or fingerprints_comparable:
        change_type = "property_change"
    else:
        return unchanged
    return QueryPlanChange(
        query_id=query_id,
        change_type=change_type,
        similarity=similarity.overall_similarity,
        details=comparison.summary,
        type_mismatches=similarity.type_mismatches,
        property_mismatches=similarity.property_mismatches,
        structure_mismatches=similarity.structure_mismatches,
    )


def generate_plan_comparison_summary(
    baseline_results: Any,
    current_results: Any,
    *,
    regression_threshold_pct: float = 20.0,
) -> PlanComparisonSummary:
    baseline_map = build_execution_map(baseline_results)
    current_map = build_execution_map(current_results)
    baseline_times, current_times = _eligible_query_times(baseline_results, current_results)
    engines_differ = _engine_name(baseline_results) != _engine_name(current_results)
    report_rows_read = results_report_rows_read(baseline_results, current_results)

    common_queries = set(baseline_map.keys()) & set(current_map.keys())

    plans_compared = 0
    plans_unchanged = 0
    plans_changed = 0
    plans_not_comparable = 0
    structural_differences: list[QueryPlanChange] = []
    performance_correlations: list[PerformanceCorrelation] = []

    comparator = QueryPlanComparator()

    for query_id in sorted(common_queries):
        baseline_exec = baseline_map[query_id]
        current_exec = current_map[query_id]

        baseline_plan = baseline_exec.get("query_plan")
        current_plan = current_exec.get("query_plan")

        if not baseline_plan or not current_plan:
            continue

        if reason := _not_comparable_reason(baseline_plan, current_plan):
            plans_not_comparable += 1
            structural_differences.append(
                QueryPlanChange(
                    query_id=query_id,
                    change_type="not_comparable",
                    similarity=None,
                    details=reason,
                )
            )
            continue

        plans_compared += 1
        change = _plan_change(query_id, baseline_plan, current_plan, comparator)
        if report_rows_read:
            change.rows_read = _rows_read(baseline_plan, current_plan)
        plan_changed = change.change_type != "unchanged"
        if plan_changed:
            plans_changed += 1
        else:
            plans_unchanged += 1
        structural_differences.append(change)

        baseline_time = baseline_times.get(query_id)
        current_time = current_times.get(query_id)

        perf_change_pct = None
        if baseline_time is not None and current_time is not None:
            perf_change_pct = ((current_time - baseline_time) / baseline_time) * 100

        is_regression = (
            plan_changed
            and not engines_differ
            and perf_change_pct is not None
            and perf_change_pct > regression_threshold_pct
        )

        correlation = PerformanceCorrelation(
            query_id=query_id,
            plan_changed=plan_changed,
            baseline_time_ms=baseline_time,
            current_time_ms=current_time,
            perf_change_pct=perf_change_pct,
            is_regression=is_regression,
        )
        performance_correlations.append(correlation)

    if plans_not_comparable:
        logger.warning("%d query plans are not comparable", plans_not_comparable)

    return PlanComparisonSummary(
        plans_not_comparable=plans_not_comparable,
        baseline_run_id=getattr(baseline_results, "run_id", "unknown"),
        current_run_id=getattr(current_results, "run_id", "unknown"),
        plans_compared=plans_compared,
        plans_unchanged=plans_unchanged,
        plans_changed=plans_changed,
        structural_differences=structural_differences,
        performance_correlations=performance_correlations,
        engines_differ=engines_differ,
    )
