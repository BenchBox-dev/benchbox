from __future__ import annotations

import logging
import re
from typing import Any

from benchbox.core.query_plans.parsers.base import QueryPlanParser
from benchbox.core.query_plans.parsers.text import bracket_content, bracketed, sort_key, split_top_level
from benchbox.core.results.query_plan_models import (
    JoinType,
    LogicalOperator,
    LogicalOperatorType,
    QueryPlanDAG,
)

logger = logging.getLogger(__name__)

_CONNECTOR_CHARS = " \t\\_|+-"
_INDEX_PREFIX_RE = re.compile(r"^\[\d+\]\s*")
_DETAIL_RE = re.compile(r"\[([^\]]*)\]|\(([^)]*)\)")
_KEYED_DETAIL_RE = re.compile(r"\s*(\w+)\s*[:=]\s*(.+)", re.IGNORECASE)


class FireboltQueryPlanParser(QueryPlanParser):
    _OPERATOR_KEYWORDS: tuple[tuple[str, LogicalOperatorType], ...] = (
        ("storedtable", LogicalOperatorType.SCAN),
        ("tablescan", LogicalOperatorType.SCAN),
        ("scan", LogicalOperatorType.SCAN),
        ("join", LogicalOperatorType.JOIN),
        ("aggregate", LogicalOperatorType.AGGREGATE),
        ("aggregation", LogicalOperatorType.AGGREGATE),
        ("sort", LogicalOperatorType.SORT),
        ("limit", LogicalOperatorType.LIMIT),
        ("projection", LogicalOperatorType.PROJECT),
        ("project", LogicalOperatorType.PROJECT),
        ("predicate", LogicalOperatorType.FILTER),
        ("filter", LogicalOperatorType.FILTER),
        ("unionall", LogicalOperatorType.UNION),
        ("union", LogicalOperatorType.UNION),
        ("window", LogicalOperatorType.WINDOW),
    )

    def __init__(self):
        super().__init__("firebolt")

    def _parse_impl(self, query_id: str, explain_output: str) -> QueryPlanDAG:
        if not explain_output or not explain_output.strip():
            raise ValueError("Empty EXPLAIN output")

        parsed = self._parse_lines(explain_output)
        if not parsed:
            raise ValueError("No operators found in EXPLAIN output")

        root = self._build_tree(parsed)
        return QueryPlanDAG(
            query_id=query_id,
            platform=self.platform_name,
            logical_root=root,
            raw_explain_output=explain_output,
        )

    def _parse_lines(self, explain_output: str) -> list[dict[str, Any]]:
        parsed: list[dict[str, Any]] = []
        for raw in explain_output.splitlines():
            if not raw.strip():
                continue
            depth = 0
            while depth < len(raw) and raw[depth] in _CONNECTOR_CHARS:
                depth += 1
            content = _INDEX_PREFIX_RE.sub("", raw[depth:].strip())
            if not content:
                continue
            if content.startswith("Recurring Node -->"):
                raise ValueError("Recurring Firebolt subplans require a reference-aware plan")
            name, _, body = content.partition(" ")
            operator = name.strip("[]():")
            if not operator:
                continue
            if name.startswith("["):
                details = [body.strip()]
            else:
                details = [
                    (match.group(1) if match.group(1) is not None else match.group(2)).strip()
                    for match in _DETAIL_RE.finditer(body)
                ]
            parsed.append({"depth": depth, "operator": operator, "details": details})
        return parsed

    def _build_tree(self, parsed: list[dict[str, Any]]) -> LogicalOperator:
        stack: list[tuple[int, LogicalOperator]] = []
        root: LogicalOperator | None = None

        for node in parsed:
            operator = self._convert(node)
            while stack and stack[-1][0] >= node["depth"]:
                stack.pop()
            if not stack:
                root = operator
            else:
                stack[-1][1].children.append(operator)
            stack.append((node["depth"], operator))

        if root is None:
            raise ValueError("Could not determine root operator")
        return root

    def _convert(self, node: dict[str, Any]) -> LogicalOperator:
        operator_str = node["operator"]
        details = node["details"]
        logical_type = self._map_operator_type(operator_str)

        kwargs: dict[str, Any] = {}
        if logical_type == LogicalOperatorType.SCAN:
            table = self._extract_detail(details, ("table", "name"))
            if table:
                kwargs["table_name"] = table.strip('"')
        elif logical_type == LogicalOperatorType.JOIN:
            mode = self._extract_detail(details, ("type", "mode")) or ""
            kwargs["join_type"] = self._classify_join_type(mode.partition("[")[0])
            condition = self._extract_detail(details, ("condition", "on", "keys")) or bracket_content(mode)
            if condition:
                kwargs["join_conditions"] = split_top_level(condition)
        elif logical_type == LogicalOperatorType.AGGREGATE:
            groups = self._extract_detail(details, ("groupby",))
            aggs = self._extract_detail(details, ("aggs", "aggregates"))
            if groups and groups.startswith("["):
                groups, _, aggs = groups.partition(" Aggregates:")
            if groups:
                kwargs["group_by_keys"] = split_top_level(bracketed(groups))
            if aggs:
                kwargs["aggregation_functions"] = split_top_level(bracketed(aggs))
        elif details and logical_type == LogicalOperatorType.PROJECT:
            kwargs["projection_expressions"] = split_top_level(details[0])
        elif details and logical_type == LogicalOperatorType.FILTER:
            kwargs["filter_expressions"] = split_top_level(details[0])
        elif details and logical_type == LogicalOperatorType.SORT:
            order = self._extract_detail(details, ("orderby",)) or details[0]
            kwargs["sort_keys"] = [self._sort_key(item) for item in split_top_level(bracketed(order))]

        physical_op = self._create_physical_operator(
            operator_str,
            properties={},
            platform_metadata={"details": "; ".join(details) or None},
        )
        return self._create_logical_operator(
            operator_type=logical_type,
            children=[],
            physical_operator=physical_op,
            **kwargs,
        )

    @classmethod
    def _map_operator_type(cls, operator: str) -> LogicalOperatorType:
        normalized = operator.lower().replace(" ", "").replace("_", "")
        for keyword, logical_type in cls._OPERATOR_KEYWORDS:
            if keyword in normalized:
                return logical_type
        return LogicalOperatorType.OTHER

    @staticmethod
    def _extract_detail(details: list[str], keys: tuple[str, ...]) -> str | None:
        wanted = {key.lower() for key in keys}
        for detail in details:
            match = _KEYED_DETAIL_RE.match(detail)
            if match and match.group(1).lower() in wanted:
                return match.group(2).strip()
        return None

    @staticmethod
    def _sort_key(text: str) -> dict[str, str]:
        match = re.fullmatch(r"(.+) (Ascending|Descending) (First|Last)", text)
        if not match:
            return sort_key(text)
        direction = "ASC" if match[2] == "Ascending" else "DESC"
        return {"expr": match[1], "direction": direction, "nulls": match[3].upper()}

    @staticmethod
    def _classify_join_type(mode: str) -> JoinType:
        declared = mode.lower()
        for keyword, join_type in (
            ("anti", JoinType.ANTI),
            ("semi", JoinType.SEMI),
            ("left", JoinType.LEFT),
            ("right", JoinType.RIGHT),
            ("full", JoinType.FULL),
            ("cross", JoinType.CROSS),
        ):
            if keyword in declared:
                return join_type
        return JoinType.INNER
