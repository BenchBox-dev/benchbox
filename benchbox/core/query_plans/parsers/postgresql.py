from __future__ import annotations

import json
import logging
import re
from typing import Any

from benchbox.core.query_plans.parsers.base import QueryPlanParser
from benchbox.core.query_plans.parsers.duckdb import DuckDBQueryPlanParser
from benchbox.core.query_plans.parsers.text import sort_key
from benchbox.core.results.query_plan_models import (
    JoinType,
    LogicalOperator,
    LogicalOperatorType,
    QueryPlanDAG,
)

logger = logging.getLogger(__name__)


def _complete_duckdb_subtree(node: LogicalOperator) -> bool:
    kind = node.operator_type
    if not node.physical_operator or node.physical_operator.platform_metadata.get("incomplete_fields"):
        return False
    if kind == LogicalOperatorType.SCAN:
        return bool(node.table_name) and not node.children
    if kind == LogicalOperatorType.JOIN:
        if len(node.children) != 2 or not node.join_type or not (node.join_conditions or node.join_type == "cross"):
            return False
    elif len(node.children) != 1 or not _has_unary_details(node):
        return False
    return all(_complete_duckdb_subtree(child) for child in node.children)


def _has_unary_details(node: LogicalOperator) -> bool:
    match node.operator_type:
        case LogicalOperatorType.PROJECT:
            return bool(node.projection_expressions)
        case LogicalOperatorType.AGGREGATE:
            return bool(node.group_by_keys or node.aggregation_functions)
        case LogicalOperatorType.FILTER:
            return bool(node.filter_expressions)
        case LogicalOperatorType.SORT:
            bounded = node.physical_operator is not None and node.physical_operator.operator_type.upper() == "TOP_N"
            return bool(node.sort_keys) and (not bounded or node.limit_count is not None)
        case LogicalOperatorType.LIMIT:
            return node.limit_count is not None
        case _:
            return False


class PostgreSQLQueryPlanParser(QueryPlanParser):
    FIELDS_NOT_PRINTED: tuple[str, ...] = ("limit",)

    _FILTER_KEYS = ("Filter", "Index Cond", "Recheck Cond", "TID Cond", "One-Time Filter", "Run Condition")
    _AGGREGATE_CALL_RE = re.compile(
        r"\b(?:count|sum|avg|min|max|stddev(?:_pop|_samp)?|variance|var_pop|var_samp|string_agg|array_agg|"
        r"bool_and|bool_or|every|bit_and|bit_or|bit_xor|json_agg|jsonb_agg|json_object_agg|jsonb_object_agg|"
        r"xmlagg|corr|covar_pop|covar_samp|regr_[a-z0-9]+|percentile_cont|percentile_disc|mode|range_agg|"
        r"range_intersect_agg)\("
    )
    _ORDER_SENSITIVE_AGGREGATE_RE = re.compile(
        r"\b(?:array_agg|string_agg|xmlagg|jsonb?_agg|jsonb?_object_agg|json_arrayagg|json_objectagg)\("
    )
    _SET_OPERATIONS = {
        "Except": LogicalOperatorType.EXCEPT,
        "Except All": "ExceptAll",
        "Intersect": LogicalOperatorType.INTERSECT,
        "Intersect All": "IntersectAll",
    }

    NODE_TYPE_MAP = {
        "Seq Scan": LogicalOperatorType.SCAN,
        "Index Scan": LogicalOperatorType.SCAN,
        "Index Only Scan": LogicalOperatorType.SCAN,
        "Bitmap Heap Scan": LogicalOperatorType.SCAN,
        "Bitmap Index Scan": LogicalOperatorType.SCAN,
        "Tid Scan": LogicalOperatorType.SCAN,
        "Foreign Scan": LogicalOperatorType.SCAN,
        "Custom Scan": LogicalOperatorType.SCAN,
        "Sample Scan": LogicalOperatorType.SCAN,
        "Function Scan": LogicalOperatorType.SCAN,
        "Table Function Scan": LogicalOperatorType.SCAN,
        "Values Scan": LogicalOperatorType.SCAN,
        "Named Tuplestore Scan": LogicalOperatorType.SCAN,
        "WorkTable Scan": LogicalOperatorType.SCAN,
        "Subquery Scan": LogicalOperatorType.SUBQUERY,
        "Nested Loop": LogicalOperatorType.JOIN,
        "Hash Join": LogicalOperatorType.JOIN,
        "Merge Join": LogicalOperatorType.JOIN,
        "Aggregate": LogicalOperatorType.AGGREGATE,
        "HashAggregate": LogicalOperatorType.AGGREGATE,
        "GroupAggregate": LogicalOperatorType.AGGREGATE,
        "Mixed Aggregate": LogicalOperatorType.AGGREGATE,
        "Sort": LogicalOperatorType.SORT,
        "Incremental Sort": LogicalOperatorType.SORT,
        "Limit": LogicalOperatorType.LIMIT,
        "Result": LogicalOperatorType.PROJECT,
        "ProjectSet": LogicalOperatorType.PROJECT,
        "Append": LogicalOperatorType.UNION,
        "MergeAppend": LogicalOperatorType.UNION,
        "SetOp": LogicalOperatorType.OTHER,
        "Recursive Union": LogicalOperatorType.UNION,
        "WindowAgg": LogicalOperatorType.WINDOW,
        "CTE Scan": LogicalOperatorType.CTE,
        "Materialize": LogicalOperatorType.OTHER,
        "Unique": LogicalOperatorType.OTHER,
        "Hash": LogicalOperatorType.OTHER,
        "Gather": LogicalOperatorType.OTHER,
        "Gather Merge": LogicalOperatorType.OTHER,
        "BitmapAnd": LogicalOperatorType.OTHER,
        "BitmapOr": LogicalOperatorType.OTHER,
        "LockRows": LogicalOperatorType.OTHER,
        "ModifyTable": LogicalOperatorType.OTHER,
    }

    JOIN_TYPE_MAP = {
        "Inner": JoinType.INNER,
        "Left": JoinType.LEFT,
        "Right": JoinType.RIGHT,
        "Full": JoinType.FULL,
        "Semi": JoinType.SEMI,
        "Anti": JoinType.ANTI,
        "Right Semi": JoinType.SEMI,
        "Right Anti": JoinType.ANTI,
    }

    def __init__(self):
        super().__init__("postgresql")

    def _parse_impl(self, query_id: str, explain_output: str) -> QueryPlanDAG:
        if not explain_output or not explain_output.strip():
            raise ValueError("Empty EXPLAIN output")

        try:
            data = json.loads(explain_output)
        except json.JSONDecodeError as e:
            raise ValueError(f"Invalid JSON in EXPLAIN output: {e}") from e

        if not isinstance(data, list) or len(data) == 0:
            raise ValueError("Expected array with plan data")

        plan_wrapper = data[0]
        if "Plan" not in plan_wrapper:
            raise ValueError("No 'Plan' key in EXPLAIN output")

        plan_data = plan_wrapper["Plan"]

        root = self._parse_plan_node(plan_data)

        estimated_cost = plan_data.get("Total Cost")
        estimated_rows = plan_data.get("Plan Rows")
        if estimated_rows is not None:
            estimated_rows = int(estimated_rows)

        return QueryPlanDAG(
            query_id=query_id,
            platform=self.platform_name,
            logical_root=root,
            estimated_cost=estimated_cost,
            estimated_rows=estimated_rows,
            raw_explain_output=explain_output,
        )

    def _parse_plan_node(self, node: dict[str, Any], ordered: bool = True) -> LogicalOperator:
        node_type = node.get("Node Type", "Unknown")

        logical_type = self.NODE_TYPE_MAP.get(node_type, LogicalOperatorType.OTHER)
        if logical_type == LogicalOperatorType.OTHER and node_type not in self.NODE_TYPE_MAP:
            logger.debug("Unknown PostgreSQL node type '%s', mapping to OTHER", node_type)

        children = []
        if "Plans" in node:
            for child_node in node["Plans"]:
                children.append(self._parse_plan_node(child_node, self._input_order_matters(node, child_node, ordered)))

        kwargs = self._extract_operator_specific_info(node, node_type, logical_type)
        if ordered and node.get("Scan Direction") == "Backward":
            kwargs.setdefault("sort_keys", [{"expr": "scan", "direction": "DESC"}])

        properties = {
            "startup_cost": node.get("Startup Cost"),
            "total_cost": node.get("Total Cost"),
            "plan_rows": node.get("Plan Rows"),
            "plan_width": node.get("Plan Width"),
            "actual_rows": node.get("Actual Rows"),
            "actual_loops": node.get("Actual Loops"),
            "actual_time": node.get("Actual Total Time"),
            "rows_removed_by_filter": node.get("Rows Removed by Filter"),
            "sort_method": node.get("Sort Method"),
        }
        if node_type == "Function Scan":
            properties["function_name"] = node.get("Function Name")
        elif node_type == "ModifyTable":
            properties["operation"] = node.get("Operation")
        properties = {k: v for k, v in properties.items() if v is not None}

        physical_op = self._create_physical_operator(
            node_type,
            properties=properties,
            platform_metadata={
                "alias": node.get("Alias"),
                "schema": node.get("Schema"),
                "parallel_aware": node.get("Parallel Aware"),
                "workers_planned": node.get("Workers Planned"),
                "workers_launched": node.get("Workers Launched"),
            },
        )

        if "Distributed Query" in node:
            physical_op.properties["nested_plan_omitted"] = True
            if node.get("Custom Plan Provider") == "Citus Adaptive":
                physical_op.properties["custom_plan_provider"] = "Citus Adaptive"
                children.extend(self._citus_children(node["Distributed Query"], physical_op.properties))
        elif node_type == "Custom Scan" and node.get("Custom Plan Provider") == "DuckDBScan":
            nested = DuckDBQueryPlanParser().parse_embedded_plan(node.get("DuckDB Execution Plan"), self)
            physical_op.properties["custom_plan_provider"] = "DuckDBScan"
            physical_op.properties["nested_plan_omitted"] = nested is None or not _complete_duckdb_subtree(nested)
            if nested is not None:
                children.append(nested)
        elif "DuckDB Execution Plan" in node:
            physical_op.properties["nested_plan_omitted"] = True
        elif node_type == "Custom Scan" and children:
            physical_op.properties["nested_plan_omitted"] = False

        operator = self._create_logical_operator(
            operator_type=logical_type,
            children=children,
            physical_operator=physical_op,
            properties=properties,
            **kwargs,
        )
        if node_type == "SetOp":
            operator.operator_type = self._SET_OPERATIONS.get(node.get("Command"), logical_type)
        physical_only = {
            "index_name": node.get("Index Name"),
            "rows_removed_by_index_recheck": node.get("Rows Removed by Index Recheck"),
        }
        physical_op.properties = physical_op.properties | {
            key: value for key, value in physical_only.items() if value is not None
        }
        return operator

    def _input_order_matters(self, node: dict[str, Any], child: dict[str, Any], ordered: bool) -> bool:
        if child.get("Parent Relationship") in ("InitPlan", "SubPlan"):
            return True
        if any(
            self._ORDER_SENSITIVE_AGGREGATE_RE.search(item)
            for item in [*(node.get("Output") or []), node.get("Filter") or ""]
        ):
            return True
        match node.get("Node Type"):
            case "Limit" | "WindowAgg" | "Unique":
                return True
            case "Sort" | "Incremental Sort" | "Merge Append" | "MergeAppend" | "Hash Join" | "Hash" | "Gather":
                return False
            case "Nested Loop":
                return ordered and child.get("Parent Relationship") != "Inner"
            case "Aggregate" if node.get("Strategy") == "Plain":
                return not node.get("Output")
            case "Aggregate" | "SetOp" if node.get("Strategy") in ("Hashed", "Mixed"):
                return False
            case _:
                return ordered

    def _citus_children(self, distributed: Any, properties: dict[str, Any]) -> list[LogicalOperator]:
        children: list[LogicalOperator] = []
        if not isinstance(distributed, dict):
            return children
        subplans = distributed.get("Subplans")
        if isinstance(subplans, list):
            for subplan in subplans:
                if isinstance(subplan, dict):
                    children.extend(self._worker_plans(subplan.get("PlannedStmt")))
        job = distributed.get("Job")
        if not isinstance(job, dict):
            return children
        if type(job.get("Task Count")) is int:
            properties["task_count"] = job["Task Count"]
        tasks = job.get("Tasks", [])
        if isinstance(tasks, list):
            properties["tasks_shown"] = len(tasks)
            for task in tasks:
                if isinstance(task, dict):
                    children.extend(self._worker_plans(task.get("Remote Plan")))
        return children

    def _worker_plans(self, statements: Any) -> list[LogicalOperator]:
        plans: list[LogicalOperator] = []
        if isinstance(statements, list):
            for item in statements:
                if isinstance(item, list):
                    plans.extend(self._worker_plans(item))
                elif isinstance(item, dict) and isinstance(item.get("Plan"), dict):
                    try:
                        plans.append(self._parse_plan_node(item["Plan"]))
                    except (AttributeError, TypeError, ValueError):
                        logger.debug("Omitting malformed Citus worker plan")
        return plans

    def _extract_operator_specific_info(
        self, node: dict[str, Any], node_type: str, logical_type: LogicalOperatorType
    ) -> dict[str, Any]:
        _extractors = {
            LogicalOperatorType.SCAN: self._extract_scan_info,
            LogicalOperatorType.JOIN: self._extract_join_info,
            LogicalOperatorType.AGGREGATE: self._extract_aggregate_info,
            LogicalOperatorType.SORT: self._extract_sort_info,
            LogicalOperatorType.CTE: self._extract_scan_info,
            LogicalOperatorType.WINDOW: self._extract_window_info,
        }

        extractor = _extractors.get(logical_type)
        kwargs = extractor(node) if extractor else {}

        filters = [value for key in self._FILTER_KEYS if (value := node.get(key))]
        for kind in ("Function", "Table Function"):
            if call := node.get(f"{kind} Call"):
                filters.append(f"{kind} Call: {call}")
            elif name := node.get(f"{kind} Name"):
                filters.append(f"{kind} Name: {name}")
        if method := node.get("Sampling Method"):
            parameters = ", ".join(node.get("Sampling Parameters") or [])
            seed = node.get("Repeatable Seed")
            filters.append(f"TABLESAMPLE {method} ({parameters})" + (f" REPEATABLE ({seed})" if seed else ""))
        if filters:
            kwargs["filter_expressions"] = filters

        if node_type == "ModifyTable" and node.get("Relation Name"):
            kwargs["table_name"] = node["Relation Name"]

        output = node.get("Output")
        if output:
            kwargs["projection_expressions"] = output if isinstance(output, list) else [output]
        if node.get("Join Type") in ("Right Semi", "Right Anti"):
            kwargs["projection_expressions"] = ["right side", *kwargs.get("projection_expressions", [])]
        if node_type == "ModifyTable" and node.get("Operation"):
            kwargs["projection_expressions"] = [
                f"operation {node['Operation']}",
                *kwargs.get("projection_expressions", []),
            ]
        if node_type in ("Merge Append", "MergeAppend"):
            kwargs.update(self._extract_sort_info(node))

        return kwargs

    @staticmethod
    def _extract_scan_info(node: dict[str, Any]) -> dict[str, Any]:
        fields: dict[str, Any] = {}
        if table_name := node.get("Relation Name") or node.get("CTE Name"):
            fields["table_name"] = table_name
        if order := node.get("Order By"):
            fields["sort_keys"] = [sort_key(order)]
        return fields

    @staticmethod
    def _extract_window_info(node: dict[str, Any]) -> dict[str, Any]:
        functions = [item for item in node.get("Output") or [] if " OVER " in item]
        if window := node.get("Window"):
            functions.append(window)
        return {"aggregation_functions": functions} if functions else {}

    def _extract_join_info(self, node: dict[str, Any]) -> dict[str, Any]:
        kwargs: dict[str, Any] = {}
        join_type_str = node.get("Join Type")
        if join_type_str:
            kwargs["join_type"] = self.JOIN_TYPE_MAP.get(join_type_str, join_type_str.lower())

        conditions = [v for k in ("Join Filter", "Hash Cond", "Merge Cond") if (v := node.get(k))]
        if conditions:
            kwargs["join_conditions"] = conditions
        return kwargs

    def _extract_aggregate_info(self, node: dict[str, Any]) -> dict[str, Any]:
        kwargs: dict[str, Any] = {}
        group_key = node.get("Group Key")
        if group_key:
            kwargs["group_by_keys"] = group_key if isinstance(group_key, list) else [group_key]
        elif grouping_sets := node.get("Grouping Sets"):
            kwargs["group_by_keys"] = sorted(
                f"({', '.join(keys)})"
                for group in grouping_sets
                for name in ("Group Keys", "Hash Keys")
                for keys in group.get(name) or []
            )
        aggregates = [item for item in node.get("Output") or [] if self._AGGREGATE_CALL_RE.search(item)]
        if aggregates:
            kwargs["aggregation_functions"] = aggregates
        return kwargs

    @staticmethod
    def _extract_sort_info(node: dict[str, Any]) -> dict[str, Any]:
        keys = node.get("Sort Key")
        if not keys:
            return {}
        return {"sort_keys": [sort_key(key) for key in (keys if isinstance(keys, list) else [keys])]}
