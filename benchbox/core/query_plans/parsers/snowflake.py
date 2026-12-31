from __future__ import annotations

import json
import logging
import re
from typing import Any

from benchbox.core.query_plans.parsers.base import QueryPlanParser
from benchbox.core.query_plans.parsers.text import bracketed, sort_key, split_top_level
from benchbox.core.results.query_plan_models import (
    JoinType,
    LogicalOperator,
    LogicalOperatorType,
    QueryPlanDAG,
)

logger = logging.getLogger(__name__)

_LABELLED_RE = re.compile(r"(\w+):\s+(.*)", re.DOTALL)
_DIRECTED_KEY_RE = re.compile(r".+\s(?:ASC|DESC)(?:\s+NULLS\s+(?:FIRST|LAST))?", re.DOTALL | re.IGNORECASE)
_WINDOW_RE = re.compile(r"\bOVER\s*\(", re.IGNORECASE)


class SnowflakeQueryPlanParser(QueryPlanParser):
    _OPERATOR_KEYWORDS: tuple[tuple[str, LogicalOperatorType], ...] = (
        ("joinfilter", LogicalOperatorType.FILTER),
        ("tablescan", LogicalOperatorType.SCAN),
        ("scan", LogicalOperatorType.SCAN),
        ("valuesclause", LogicalOperatorType.SCAN),
        ("generator", LogicalOperatorType.SCAN),
        ("join", LogicalOperatorType.JOIN),
        ("aggregate", LogicalOperatorType.AGGREGATE),
        ("groupingsets", LogicalOperatorType.AGGREGATE),
        ("sort", LogicalOperatorType.SORT),
        ("limit", LogicalOperatorType.LIMIT),
        ("withreference", LogicalOperatorType.PROJECT),
        ("withclause", LogicalOperatorType.CTE),
        ("result", LogicalOperatorType.PROJECT),
        ("projection", LogicalOperatorType.PROJECT),
        ("project", LogicalOperatorType.PROJECT),
        ("filter", LogicalOperatorType.FILTER),
        ("unionall", LogicalOperatorType.UNION),
        ("union", LogicalOperatorType.UNION),
        ("intersect", LogicalOperatorType.INTERSECT),
        ("except", LogicalOperatorType.EXCEPT),
        ("minus", LogicalOperatorType.EXCEPT),
        ("window", LogicalOperatorType.WINDOW),
    )

    def __init__(self):
        super().__init__("snowflake")

    def _parse_impl(self, query_id: str, explain_output: str) -> QueryPlanDAG:
        if not explain_output or not explain_output.strip():
            raise ValueError("Empty EXPLAIN output")

        try:
            payload = json.loads(explain_output)
        except json.JSONDecodeError as exc:
            raise ValueError(f"EXPLAIN output is not valid JSON: {exc}") from exc

        nodes = self._collect_nodes(payload)
        if not nodes:
            raise ValueError("No operators found in EXPLAIN USING JSON output")

        root_node = self._find_root(nodes)
        if root_node is None:
            raise ValueError("Could not determine root operator from parentOperators links")

        root = self._build_operator(root_node, nodes, visited=set())

        return QueryPlanDAG(
            query_id=query_id,
            platform=self.platform_name,
            logical_root=root,
            raw_explain_output=explain_output,
        )

    @staticmethod
    def _collect_nodes(payload: Any) -> dict[int, dict[str, Any]]:
        if not isinstance(payload, dict):
            return {}
        operations = payload.get("Operations")
        nodes: dict[int, dict[str, Any]] = {}
        if not isinstance(operations, list):
            return nodes
        for step in operations:
            step_nodes = step if isinstance(step, list) else [step]
            for node in step_nodes:
                if isinstance(node, dict) and "id" in node:
                    try:
                        node_id = int(node["id"])
                    except (TypeError, ValueError):
                        continue
                    nodes[node_id] = node
        return nodes

    @staticmethod
    def _parent_ids(node: dict[str, Any]) -> list[int]:
        parents = node.get("parentOperators")
        if parents is None:
            return []
        if not isinstance(parents, list):
            parents = [parents]
        result: list[int] = []
        for parent in parents:
            try:
                result.append(int(parent))
            except (TypeError, ValueError):
                continue
        return result

    def _find_root(self, nodes: dict[int, dict[str, Any]]) -> dict[str, Any] | None:
        roots = [node for node in nodes.values() if not self._parent_ids(node)]
        if not roots:
            return None
        if len(roots) == 1:
            return roots[0]
        return max(roots, key=lambda n: (self._reachable_count(int(n.get("id", 0)), nodes), -int(n.get("id", 0))))

    def _reachable_count(self, node_id: int, nodes: dict[int, dict[str, Any]]) -> int:
        seen: set[int] = set()
        stack = [node_id]
        while stack:
            current = stack.pop()
            if current in seen:
                continue
            seen.add(current)
            stack.extend(other_id for other_id, other in nodes.items() if current in self._parent_ids(other))
        return len(seen)

    def _build_operator(
        self,
        node: dict[str, Any],
        nodes: dict[int, dict[str, Any]],
        visited: set[int],
    ) -> LogicalOperator:
        node_id = int(node.get("id", -1))
        visited = visited | {node_id}

        child_nodes = [
            other for other_id, other in nodes.items() if node_id in self._parent_ids(other) and other_id not in visited
        ]
        child_nodes.sort(key=lambda n: int(n.get("id", 0)))
        children = [self._build_operator(child, nodes, visited) for child in child_nodes]

        operation = str(node.get("operation", "")).strip()
        logical_type = self._map_operator_type(operation)
        expressions = self._expressions(node)

        kwargs: dict[str, Any] = {}
        if logical_type == LogicalOperatorType.SCAN:
            table = self._extract_table(node)
            if table:
                kwargs["table_name"] = table
        elif logical_type == LogicalOperatorType.JOIN:
            kwargs["join_type"] = self._classify_join_type(operation)
            kwargs["join_conditions"] = expressions
        elif logical_type == LogicalOperatorType.AGGREGATE:
            kwargs.update(self._aggregate_fields(expressions))
        elif logical_type == LogicalOperatorType.SORT:
            kwargs.update(self._order_fields(expressions, sorted_output=True, limited="limit" in operation.lower()))
        elif logical_type == LogicalOperatorType.LIMIT:
            kwargs.update(self._order_fields(expressions, sorted_output=False, limited=True))
        elif logical_type == LogicalOperatorType.WINDOW:
            kwargs["projection_expressions"] = self._window_expressions(expressions)
        if logical_type in (LogicalOperatorType.SCAN, LogicalOperatorType.PROJECT):
            kwargs["projection_expressions"] = expressions
        elif logical_type == LogicalOperatorType.FILTER:
            kwargs["filter_expressions"] = expressions

        physical_op = self._create_physical_operator(
            operation or "Unknown",
            properties={},
            platform_metadata={
                "node_id": node.get("id"),
                "details": " ".join(expressions) if expressions else None,
            },
        )

        return self._create_logical_operator(
            operator_type=logical_type,
            children=children,
            physical_operator=physical_op,
            **kwargs,
        )

    @classmethod
    def _map_operator_type(cls, operation: str) -> LogicalOperatorType:
        normalized = operation.lower().replace(" ", "").replace("_", "")
        for keyword, logical_type in cls._OPERATOR_KEYWORDS:
            if keyword in normalized:
                return logical_type
        return LogicalOperatorType.OTHER

    @staticmethod
    def _extract_table(node: dict[str, Any]) -> str | None:
        objects = node.get("objects")
        if isinstance(objects, list) and objects:
            return str(objects[0]).strip()
        if isinstance(objects, str) and objects.strip():
            return objects.strip()
        return None

    @staticmethod
    def _classify_join_type(operation: str) -> JoinType:
        declared = operation.lower()
        for keyword, join_type in (
            ("anti", JoinType.ANTI),
            ("semi", JoinType.SEMI),
            ("left", JoinType.LEFT),
            ("right", JoinType.RIGHT),
            ("full", JoinType.FULL),
            ("cross", JoinType.CROSS),
            ("cartesian", JoinType.CROSS),
        ):
            if keyword in declared:
                return join_type
        return JoinType.INNER

    @staticmethod
    def _expressions(node: dict[str, Any]) -> list[str] | None:
        expressions = node.get("expressions")
        if isinstance(expressions, list) and expressions:
            return [str(item).strip() for item in expressions if str(item).strip()] or None
        if isinstance(expressions, str) and expressions.strip():
            return [expressions.strip()]
        return None

    @staticmethod
    def _items(expressions: list[str] | None) -> list[str]:
        return [item for expression in expressions or [] for item in split_top_level(expression)]

    @classmethod
    def _aggregate_fields(cls, expressions: list[str] | None) -> dict[str, list[str]]:
        names = {"aggExprs": "aggregation_functions", "groupKeys": "group_by_keys", "groupBy": "group_by_keys"}
        fields: dict[str, list[str]] = {}
        for item in cls._items(expressions):
            match = _LABELLED_RE.fullmatch(item)
            if not match and re.match(r"[\w.]+\s*\(", item):
                fields.setdefault("aggregation_functions", []).append(item)
                continue
            if not match or match[1] not in names or names[match[1]] in fields:
                raise ValueError("Unrecognized Snowflake aggregate expressions")
            fields[names[match[1]]] = split_top_level(bracketed(match[2]))
        if not any(fields.values()):
            raise ValueError("Snowflake aggregate has no expressions")
        return fields

    @classmethod
    def _order_fields(cls, expressions: list[str] | None, *, sorted_output: bool, limited: bool) -> dict[str, Any]:
        counts = {"rowCount": "limit_count", "offset": "offset_count"}
        fields: dict[str, Any] = {}
        keys: list[str] = []
        for item in cls._items(expressions):
            match = _LABELLED_RE.fullmatch(item)
            if not match and sorted_output and _DIRECTED_KEY_RE.fullmatch(item):
                keys.append(item)
            elif match and sorted_output and match[1] == "sortKey":
                keys.extend(split_top_level(bracketed(match[2])))
            elif match and limited and match[1] in counts and counts[match[1]] not in fields and match[2].isdecimal():
                fields[counts[match[1]]] = int(match[2])
            else:
                raise ValueError("Unrecognized Snowflake sort or limit expressions")
        if sorted_output and (not keys or not all(_DIRECTED_KEY_RE.fullmatch(key) for key in keys)):
            raise ValueError("Snowflake sort expressions are incomplete")
        if limited and "limit_count" not in fields:
            raise ValueError("Snowflake sort or limit expressions are incomplete")
        if keys:
            fields["sort_keys"] = [sort_key(key) for key in keys]
        return fields

    @classmethod
    def _window_expressions(cls, expressions: list[str] | None) -> list[str]:
        items = cls._items(expressions)
        if not items or not all(_WINDOW_RE.search(item) for item in items):
            raise ValueError("Unrecognized Snowflake window expressions")
        return items
