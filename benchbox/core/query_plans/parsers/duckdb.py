from __future__ import annotations

import json
import logging
import re
from typing import Any

from benchbox.core.query_plans.parsers.base import (
    QueryPlanParser,
    strip_estimate_keys,
    strip_estimates,
)
from benchbox.core.query_plans.parsers.text import sort_key
from benchbox.core.results.query_plan_models import (
    JoinType,
    LogicalOperator,
    LogicalOperatorType,
    QueryPlanDAG,
)

logger = logging.getLogger(__name__)

_EMBEDDED_FIELDS = {
    LogicalOperatorType.SCAN: ("Table", "Filters", "File Filters", "Projections"),
    LogicalOperatorType.JOIN: ("Join Type", "Conditions", "Condition"),
    LogicalOperatorType.AGGREGATE: ("Aggregates", "Groups"),
    LogicalOperatorType.FILTER: ("Expression",),
    LogicalOperatorType.PROJECT: ("Projections",),
    LogicalOperatorType.SORT: ("Order By", "Top", "Offset"),
    LogicalOperatorType.LIMIT: ("Limit", "Offset"),
}

_DECLARED_JOIN_TYPES: dict[str, JoinType] = {
    "INNER": JoinType.INNER,
    "LEFT": JoinType.LEFT,
    "RIGHT": JoinType.RIGHT,
    "OUTER": JoinType.FULL,
    "FULL": JoinType.FULL,
    "SEMI": JoinType.SEMI,
    "RIGHT_SEMI": JoinType.SEMI,
    "ANTI": JoinType.ANTI,
    "RIGHT_ANTI": JoinType.ANTI,
    "MARK": JoinType.MARK,
    "SINGLE": JoinType.SINGLE,
}


def _without_directories(file_filter: str) -> str:
    if "filename" not in file_filter:
        return file_filter
    return re.sub(r"'(?:[^']*?/)?((?:[^'/=]+=[^'/]*/)*[^'/]*)'", r"'\1'", file_filter)


def extract_explain_json(rows: Any) -> str | None:
    for row in rows or []:
        if row is None or len(row) < 2:
            continue
        value = row[1]
        if isinstance(value, (dict, list)):
            return json.dumps(value)
        if isinstance(value, str):
            try:
                json.loads(value)
            except ValueError:
                continue
            return value
    return None


class DuckDBQueryPlanParser(QueryPlanParser):
    FIELDS_NOT_PRINTED: tuple[str, ...] = ()

    def __init__(self):
        super().__init__("duckdb")

    def _parse_impl(self, query_id: str, explain_output: str) -> QueryPlanDAG:
        if not explain_output or not explain_output.strip():
            raise ValueError("Empty EXPLAIN output")

        stripped = explain_output.strip()

        if self._is_json_format(stripped):
            try:
                return self._parse_json_format(query_id, explain_output)
            except Exception as e:
                logger.warning(
                    "JSON format parse failed for %s: %s, falling back to text parser",
                    query_id,
                    e,
                )

        return self._parse_text_format(query_id, explain_output)

    def _is_json_format(self, explain_output: str) -> bool:
        stripped = explain_output.strip()
        return stripped.startswith("{") or stripped.startswith("[")

    def _parse_json_format(self, query_id: str, explain_output: str) -> QueryPlanDAG:
        try:
            data = json.loads(explain_output)
        except json.JSONDecodeError as e:
            raise ValueError(f"Invalid JSON format: {e}") from e

        if isinstance(data, list):
            if not data:
                raise ValueError("Empty JSON array")
            data = data[0] if len(data) == 1 else {"children": data}

        root_node = self._find_plan_root_in_json(data)
        if not root_node:
            raise ValueError("Could not find plan root in JSON structure")

        logical_root = self._parse_json_node(root_node, self)

        return QueryPlanDAG(
            query_id=query_id,
            platform=self.platform_name,
            logical_root=logical_root,
            raw_explain_output=explain_output,
        )

    @staticmethod
    def _operator_name(node: dict[str, Any]) -> str:
        name = node.get("operator_name") or node.get("name") or node.get("operator_type") or node.get("type")
        return name.strip() if isinstance(name, str) else ""

    def _find_plan_root_in_json(self, data: Any, *, embedded: bool = False) -> dict[str, Any] | None:
        wrappers = ("QUERY_PLAN", "RESULT", "RESULT_COLLECTOR", "EXPLAIN", "QUERY", "EXPLAIN_ANALYZE")
        while isinstance(data, dict):
            if data.get("operator"):
                children = data["operator"]
            else:
                name = self._operator_name(data)
                if name and name.upper() not in wrappers:
                    return data
                children = data.get("children")
            if not isinstance(children, list) or not children or (embedded and len(children) != 1):
                break
            data = children[0]
        return None

    def parse_embedded_plan(self, data: Any, owner: QueryPlanParser) -> LogicalOperator | None:
        if isinstance(data, list) and len(data) == 1:
            data = data[0]
        root = self._find_plan_root_in_json(data, embedded=True)
        if root is None:
            return None
        try:
            return self._parse_json_node(root, owner)
        except ValueError:
            return None

    def _join_fields(self, raw_extra: Any, logical_extra: str, operator_name: str, *, embedded: bool) -> dict[str, Any]:
        fields: dict[str, Any] = {}
        join_type = self._declared_join_type(raw_extra)
        if not join_type and (not embedded or operator_name == "CROSS_PRODUCT"):
            join_type = self._extract_join_type_from_operator(operator_name)
        if join_type:
            fields["join_type"] = join_type
        conditions = self._declared_expressions(raw_extra, logical_extra, "Conditions", "Condition")
        if conditions:
            fields["join_conditions"] = conditions
        return fields

    @staticmethod
    def _json_extra(raw_extra: Any, *, embedded: bool) -> tuple[str, str]:
        if isinstance(raw_extra, dict):
            extra_info = json.dumps(raw_extra)
            if embedded:
                return extra_info, ""
            stripped_extra = strip_estimate_keys(raw_extra)
            return extra_info, json.dumps(stripped_extra) if stripped_extra else ""
        if not isinstance(raw_extra, str):
            raise ValueError("Invalid DuckDB operator metadata")
        return raw_extra, "" if embedded else strip_estimates(raw_extra)

    def _parse_json_node(self, node: dict[str, Any], owner: QueryPlanParser) -> LogicalOperator:
        if not isinstance(node, dict):
            raise ValueError("Invalid DuckDB operator")
        operator_name = self._operator_name(node) or "UNKNOWN"
        operator_type = self._harmonize_duckdb_operator(operator_name)
        child_nodes = node.get("children", [])
        if not isinstance(child_nodes, list):
            raise ValueError("Invalid DuckDB operator children")
        children = [self._parse_json_node(child, owner) for child in child_nodes]
        raw_extra = node.get("extra_info", "")
        extra_info, logical_extra = self._json_extra(raw_extra, embedded=owner is not self)

        _timing = node.get("timing")
        _cardinality = node.get("cardinality")
        if _cardinality is None:
            _cardinality = node.get("operator_cardinality")
        if _cardinality is None:
            _cardinality = node.get("intermediate_rows")
        kwargs: dict[str, Any] = {}
        if operator_type == LogicalOperatorType.SCAN:
            kwargs = self._scan_fields(raw_extra, extra_info, embedded=owner is not self)
        elif operator_type == LogicalOperatorType.FILTER:
            filters = self._declared_expressions(raw_extra, logical_extra, "Expression")
            if filters:
                kwargs = {"filter_expressions": filters}
        elif operator_type == LogicalOperatorType.JOIN:
            kwargs = self._join_fields(raw_extra, logical_extra, operator_name, embedded=owner is not self)
        elif operator_type == LogicalOperatorType.AGGREGATE:
            kwargs = self._aggregate_fields(raw_extra, logical_extra)
        elif operator_type == LogicalOperatorType.SORT:
            kwargs = self._sort_fields(raw_extra, logical_extra)
        elif operator_type == LogicalOperatorType.LIMIT:
            kwargs = self._limit_fields(raw_extra, "Limit")
            if "limit_count" not in kwargs and isinstance(raw_extra, dict) and raw_extra.get("Limit") is not None:
                kwargs["filter_expressions"] = [f"Limit: {raw_extra['Limit']}"]
        elif operator_type in (LogicalOperatorType.PROJECT, LogicalOperatorType.WINDOW) and isinstance(raw_extra, dict):
            projections = self._declared_list(raw_extra.get("Projections"))
            if projections:
                is_window = operator_type == LogicalOperatorType.WINDOW
                kwargs = {"aggregation_functions" if is_window else "projection_expressions": projections}
        elif sample := self._sample_clause(raw_extra):
            kwargs = {"filter_expressions": sample}

        rows_scanned = node.get("rows_scanned", node.get("operator_rows_scanned"))
        physical_op = owner._create_physical_operator(
            operator_name,
            properties={
                "timing": _timing if _timing is not None else node.get("operator_timing"),
                "cardinality": _cardinality,
                **({"rows_scanned": rows_scanned} if rows_scanned is not None else {}),
            },
            platform_metadata={"extra_info": extra_info} if extra_info else {},
        )
        if owner is not self and not self._complete_embedded_fields(operator_type, raw_extra):
            physical_op.platform_metadata["incomplete_fields"] = True

        return owner._create_logical_operator(
            operator_type=operator_type,
            children=children,
            physical_operator=physical_op,
            **kwargs,
        )

    @classmethod
    def _complete_embedded_fields(cls, kind: LogicalOperatorType, raw_extra: Any) -> bool:
        if not isinstance(raw_extra, dict):
            return False
        if "Conditions" in raw_extra and "Condition" in raw_extra:
            return False
        supported = _EMBEDDED_FIELDS.get(kind, ())
        return all(
            key in supported and cls._valid_embedded_field(raw_extra, key) for key in strip_estimate_keys(raw_extra)
        )

    @classmethod
    def _valid_embedded_field(cls, fields: dict[str, Any], key: str) -> bool:
        value = fields[key]
        if key in ("Offset", "Limit", "Top"):
            is_percentage = key == "Limit" and isinstance(value, str) and value.endswith("%")
            return is_percentage or cls._declared_int(fields, key) is not None
        if isinstance(value, str):
            return bool(value.strip())
        if key in ("Table", "Join Type") or not isinstance(value, list):
            return False
        return all(isinstance(item, str) and item.strip() for item in value)

    def _scan_fields(self, raw_extra: Any, extra_info: str, *, embedded: bool) -> dict[str, Any]:
        fields: dict[str, Any] = {}
        table_name = self._extract_table_from_extra_info(extra_info)
        if table_name:
            fields["table_name"] = table_name if embedded else table_name.rsplit(".", 1)[-1].strip('"')
        if isinstance(raw_extra, dict):
            filters = self._declared_list(raw_extra.get("Filters")) + self._sample_clause(raw_extra)
            filters += [
                f"File Filters: {_without_directories(entry)}"
                for entry in self._declared_list(raw_extra.get("File Filters"))
            ]
            if filters:
                fields["filter_expressions"] = filters
            projections = self._declared_list(raw_extra.get("Projections"))
            if projections:
                fields["projection_expressions"] = projections
        return fields

    @staticmethod
    def _sample_clause(raw_extra: Any) -> list[str]:
        if not isinstance(raw_extra, dict):
            return []
        return [f"{key}: {raw_extra[key]}" for key in ("Sample Method", "Sample Size") if raw_extra.get(key)]

    def _aggregate_fields(self, raw_extra: Any, logical_extra: str) -> dict[str, Any]:
        declared = raw_extra if isinstance(raw_extra, dict) else {}
        functions = self._declared_list(declared.get("Aggregates"))
        groups = self._declared_list(declared.get("Groups"))
        fields: dict[str, Any] = {}
        if groups:
            fields["group_by_keys"] = groups
        if functions:
            fields["aggregation_functions"] = functions
        elif logical_extra and not groups:
            fields["aggregation_functions"] = [logical_extra]
        return fields

    def _sort_fields(self, raw_extra: Any, logical_extra: str) -> dict[str, Any]:
        sort_keys = self._declared_sort_keys(raw_extra)
        if sort_keys:
            return {"sort_keys": sort_keys, **self._limit_fields(raw_extra, "Top")}
        if logical_extra:
            return {"sort_keys": [{"expr": logical_extra, "direction": "ASC"}]}
        return {}

    def _limit_fields(self, raw_extra: Any, count_key: str) -> dict[str, Any]:
        fields: dict[str, Any] = {}
        limit_count = self._declared_int(raw_extra, count_key)
        if limit_count is not None:
            fields["limit_count"] = limit_count
        offset_count = self._declared_int(raw_extra, "Offset")
        if offset_count:
            fields["offset_count"] = offset_count
        return fields

    @staticmethod
    def _declared_join_type(raw_extra: Any) -> JoinType | str | None:
        if not isinstance(raw_extra, dict):
            return None
        declared = raw_extra.get("Join Type")
        if not isinstance(declared, str) or not declared.strip():
            return None
        normalized = declared.strip().upper().replace(" ", "_")
        return _DECLARED_JOIN_TYPES.get(normalized, normalized.lower())

    @staticmethod
    def _declared_list(declared: Any) -> list[str]:
        if isinstance(declared, str):
            declared = declared.splitlines()
        if not isinstance(declared, list):
            return []
        return [entry.strip() for entry in declared if isinstance(entry, str) and entry.strip()]

    @classmethod
    def _declared_expressions(cls, raw_extra: Any, logical_extra: str, *keys: str) -> list[str]:
        if isinstance(raw_extra, dict):
            for key in keys:
                declared = cls._declared_list(raw_extra.get(key))
                if declared:
                    return declared
        return [logical_extra] if logical_extra else []

    @staticmethod
    def _declared_sort_keys(raw_extra: Any) -> list[dict[str, str]]:
        if not isinstance(raw_extra, dict):
            return []
        declared = raw_extra.get("Order By")
        entries = [declared] if isinstance(declared, str) else declared
        if not isinstance(entries, list):
            return []
        sort_keys = []
        for entry in entries:
            if not isinstance(entry, str):
                continue
            for line in entry.splitlines():
                key = line.strip()
                if not key:
                    continue
                sort_keys.append(sort_key(key))
        return sort_keys

    @staticmethod
    def _declared_int(raw_extra: Any, key: str) -> int | None:
        declared = raw_extra.get(key) if isinstance(raw_extra, dict) else None
        if isinstance(declared, str) and declared.strip().isascii() and declared.strip().isdigit():
            return int(declared)
        return declared if type(declared) is int and declared >= 0 else None

    def _extract_table_from_extra_info(self, extra_info: str) -> str | None:
        if not extra_info:
            return None
        if extra_info.startswith("{"):
            try:
                parsed = json.loads(extra_info)
                if isinstance(parsed, dict) and "Table" in parsed:
                    table = parsed["Table"]
                    return table.strip() if isinstance(table, str) else None
            except (json.JSONDecodeError, TypeError):
                pass
        lines = extra_info.strip().split("\n")
        for line in lines:
            line = line.strip()
            if line and re.match(r"^[a-zA-Z_][a-zA-Z0-9_]*$", line):
                return line
        return None

    def _parse_text_format(self, query_id: str, explain_output: str) -> QueryPlanDAG:
        branching_detected = self._detect_branching_structure(explain_output)
        if branching_detected:
            raise ValueError(
                f"DuckDB text plan for '{query_id}' contains branching structure (joins/unions) "
                "that cannot be accurately parsed from box-drawing format. The text parser "
                "would flatten the tree into a linear chain, producing incorrect fingerprints "
                "and misleading comparison results. "
                "Use EXPLAIN (FORMAT JSON) for accurate plan capture. "
                "See: https://duckdb.org/docs/sql/query_syntax/explain "
                f"Branching indicators found: {branching_detected}"
            )

        operators = self._parse_text_operators(explain_output)

        if not operators:
            raise ValueError("No operators found in EXPLAIN output")

        root = self._build_operator_tree(operators)

        logger.warning(
            "Query %s: Parsed from text format (limited fidelity). Use EXPLAIN (FORMAT JSON) for full plan structure.",
            query_id,
        )

        return QueryPlanDAG(
            query_id=query_id,
            platform=self.platform_name,
            logical_root=root,
            raw_explain_output=explain_output,
        )

    def _detect_branching_structure(self, explain_output: str) -> str | None:
        indicators = []

        join_patterns = ["HASH_JOIN", "NESTED_LOOP_JOIN", "PIECEWISE_MERGE_JOIN", "MERGE_JOIN", "CROSS_JOIN", "JOIN"]
        for pattern in join_patterns:
            if pattern in explain_output.upper():
                indicators.append(f"JOIN operator: {pattern}")

        set_patterns = ["UNION", "INTERSECT", "EXCEPT"]
        for pattern in set_patterns:
            if pattern in explain_output.upper():
                indicators.append(f"SET operator: {pattern}")

        if "┬" in explain_output:
            fork_count = explain_output.count("┬")
            if fork_count > 0:
                pass

        lines = explain_output.split("\n")
        box_starts_by_line = []
        for i, line in enumerate(lines):
            if "┌" in line:
                starts = line.count("┌")
                if starts > 1:
                    indicators.append(f"Multiple boxes on line {i + 1} (parallel branches)")
                box_starts_by_line.append((i, starts))

        if indicators:
            return "; ".join(indicators)
        return None

    def _parse_text_operators(self, explain_output: str) -> list[dict[str, Any]]:
        operators = []
        lines = explain_output.strip().split("\n")

        current_operator = None
        collecting_details = False

        for line in lines:
            if "┌" in line and "┐" in line:
                collecting_details = False
                current_operator = None
            elif "│" in line and not collecting_details:
                content = line.strip("│ \t")
                content = content.strip()

                if content and content.replace("_", "").replace(" ", "").isalnum():
                    if content.isupper() or any(
                        op in content.upper()
                        for op in [
                            "SCAN",
                            "JOIN",
                            "FILTER",
                            "PROJECTION",
                            "AGGREGATE",
                            "GROUP",
                            "SORT",
                            "ORDER",
                            "LIMIT",
                            "HASH",
                            "NESTED",
                            "MERGE",
                        ]
                    ):
                        current_operator = {
                            "operator_type": content,
                            "details": [],
                            "properties": {},
                        }
                        operators.append(current_operator)
                        collecting_details = True
            elif "│" in line and collecting_details and current_operator:
                content = line.strip("│ \t")
                content = content.strip()

                if content and "─" not in content:
                    current_operator["details"].append(content)

        return operators

    def _build_operator_tree(self, operators: list[dict[str, Any]]) -> LogicalOperator:
        if not operators:
            raise ValueError("No operators to build tree from")

        logical_operators = []

        for op_dict in reversed(operators):
            logical_op = self._convert_to_logical_operator(op_dict, logical_operators[-1:] if logical_operators else [])
            logical_operators.append(logical_op)

        return logical_operators[-1] if logical_operators else self._create_fallback_operator()

    def _convert_to_logical_operator(
        self,
        op_dict: dict[str, Any],
        children: list[LogicalOperator],
    ) -> LogicalOperator:
        operator_type_str = op_dict["operator_type"]
        details = op_dict["details"]

        logical_type = self._harmonize_duckdb_operator(operator_type_str)

        kwargs: dict[str, Any] = {}

        if logical_type == LogicalOperatorType.SCAN:
            table_name = self._extract_table_name_from_details(details)
            if table_name:
                kwargs["table_name"] = table_name

        elif logical_type == LogicalOperatorType.FILTER:
            raw_exprs = [d for d in details if d and not d.startswith("Filters:")]
            filter_exprs = self._join_wrapped_expressions(raw_exprs)
            if filter_exprs:
                kwargs["filter_expressions"] = filter_exprs

        elif logical_type == LogicalOperatorType.AGGREGATE:
            agg_funcs = [
                d for d in details if any(func in d.lower() for func in ["sum(", "count(", "avg(", "min(", "max("])
            ]
            if agg_funcs:
                kwargs["aggregation_functions"] = agg_funcs

        elif logical_type == LogicalOperatorType.SORT:
            sort_keys = []
            for detail in details:
                if "ASC" in detail or "DESC" in detail:
                    sort_keys.append(sort_key(detail))
            if sort_keys:
                kwargs["sort_keys"] = sort_keys

        physical_op = self._create_physical_operator(
            operator_type_str,
            properties={},
            platform_metadata={"details": details},
        )

        return self._create_logical_operator(
            operator_type=logical_type,
            children=children,
            physical_operator=physical_op,
            **kwargs,
        )

    @staticmethod
    def _join_wrapped_expressions(fragments: list[str]) -> list[str]:
        joined: list[str] = []
        buffer = ""
        depth = 0
        for fragment in fragments:
            buffer += fragment
            depth += fragment.count("(") - fragment.count(")")
            if depth <= 0:
                joined.append(buffer)
                buffer = ""
                depth = 0
        if buffer:
            joined.append(buffer)
        return joined

    def _harmonize_duckdb_operator(self, duckdb_operator: str) -> LogicalOperatorType:
        normalized = duckdb_operator.upper().strip()

        if normalized in ["SEQ_SCAN", "INDEX_SCAN", "TABLE_SCAN", "PARQUET_SCAN"] or normalized.startswith("READ_"):
            return LogicalOperatorType.SCAN

        if normalized == "FILTER":
            return LogicalOperatorType.FILTER

        if any(
            join_type in normalized
            for join_type in ["HASH_JOIN", "NESTED_LOOP_JOIN", "PIECEWISE_MERGE_JOIN", "JOIN", "CROSS_PRODUCT"]
        ):
            return LogicalOperatorType.JOIN

        if normalized in ["HASH_GROUP_BY", "PERFECT_HASH_GROUP_BY", "AGGREGATE"]:
            return LogicalOperatorType.AGGREGATE

        if normalized in ["ORDER_BY", "TOP_N", "SORT"]:
            return LogicalOperatorType.SORT

        if normalized == "LIMIT":
            return LogicalOperatorType.LIMIT

        if normalized in ["PROJECTION", "RESULT_COLLECTOR"]:
            return LogicalOperatorType.PROJECT

        if "UNION" in normalized:
            return LogicalOperatorType.UNION
        if "INTERSECT" in normalized:
            return LogicalOperatorType.INTERSECT
        if "EXCEPT" in normalized:
            return LogicalOperatorType.EXCEPT

        if "WINDOW" in normalized:
            return LogicalOperatorType.WINDOW

        if "CTE" in normalized or "MATERIALIZED" in normalized:
            return LogicalOperatorType.CTE

        return self._harmonize_operator_type(duckdb_operator)

    def _extract_table_name_from_details(self, details: list[str]) -> str | None:
        for detail in details:
            if detail and re.match(r"^[a-zA-Z_][a-zA-Z0-9_]*$", detail):
                return detail
        return None

    def _extract_join_type_from_operator(self, operator_type: str) -> str:
        normalized = operator_type.upper()

        if "INNER" in normalized:
            return "inner"
        elif "LEFT" in normalized:
            return "left"
        elif "RIGHT" in normalized:
            return "right"
        elif "FULL" in normalized:
            return "full"
        elif "CROSS" in normalized:
            return "cross"
        else:
            return "inner"

    def _create_fallback_operator(self) -> LogicalOperator:
        return self._create_logical_operator(
            operator_type=LogicalOperatorType.OTHER,
            properties={"note": "Fallback operator due to parsing failure"},
        )
