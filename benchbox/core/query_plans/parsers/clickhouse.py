from __future__ import annotations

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


_JOIN_TYPES = {
    "INNER": JoinType.INNER,
    "LEFT": JoinType.LEFT,
    "RIGHT": JoinType.RIGHT,
    "FULL": JoinType.FULL,
    "CROSS": JoinType.CROSS,
}
_STRICTNESS_JOIN_TYPES = {"SEMI": JoinType.SEMI, "ANTI": JoinType.ANTI}


class ClickHouseQueryPlanParser(QueryPlanParser):
    _OPERATOR_KEYWORDS: tuple[tuple[str, LogicalOperatorType], ...] = (
        ("joinlazycolumns", LogicalOperatorType.OTHER),
        ("buildruntimefilter", LogicalOperatorType.OTHER),
        ("lazilyreadfrom", LogicalOperatorType.OTHER),
        ("readfromcommonbuffer", LogicalOperatorType.OTHER),
        ("readfrommergetree", LogicalOperatorType.SCAN),
        ("readfrommemorystorage", LogicalOperatorType.SCAN),
        ("readfrompreparedsource", LogicalOperatorType.SCAN),
        ("readfromremote", LogicalOperatorType.SCAN),
        ("readfromstorage", LogicalOperatorType.SCAN),
        ("readfrom", LogicalOperatorType.SCAN),
        ("mergetreethread", LogicalOperatorType.SCAN),
        ("mergingaggregated", LogicalOperatorType.AGGREGATE),
        ("aggregating", LogicalOperatorType.AGGREGATE),
        ("aggregat", LogicalOperatorType.AGGREGATE),
        ("arrayjoin", LogicalOperatorType.OTHER),
        ("join", LogicalOperatorType.JOIN),
        ("filter", LogicalOperatorType.FILTER),
        ("mergingsorted", LogicalOperatorType.SORT),
        ("mergesorting", LogicalOperatorType.SORT),
        ("partialsorting", LogicalOperatorType.SORT),
        ("finishsorting", LogicalOperatorType.SORT),
        ("sorting", LogicalOperatorType.SORT),
        ("limitby", LogicalOperatorType.LIMIT),
        ("limit", LogicalOperatorType.LIMIT),
        ("offset", LogicalOperatorType.LIMIT),
        ("window", LogicalOperatorType.WINDOW),
        ("union", LogicalOperatorType.UNION),
        ("distinct", LogicalOperatorType.OTHER),
        ("expression", LogicalOperatorType.PROJECT),
    )

    _NODE_PATTERN = re.compile(r"^(?P<name>[A-Za-z][\w]*)\s*(?:\((?P<details>.*)\))?\s*$")

    _FILTER_STEP_LABEL = re.compile(r"\b(?:PREWHERE|WHERE|HAVING)\b")

    _ACTION_LINE = re.compile(r"^(?:INPUT|COLUMN|FUNCTION|ALIAS|ARRAY JOIN|PLACEHOLDER)\b")
    _DETAIL_LINE = re.compile(
        r"^(?:(?P<key>[A-Za-z][\w -]*):(?:\s+(?P<value>.*))?$"
        r"|(?P<counter>Limit|Offset|Length) (?P<count>\d+)$"
        r"|(?:Prewhere|Row level filter|Per-stream|Virtual row conversions)\b.*|.*\bWITH FILL\b.*)"
    )
    _LITERAL_TYPE = re.compile(
        r"(?<![A-Za-z0-9_.])(-?\d+(?:\.\d*)?(?:e[+-]?\d+)?|'(?:[^'\\]|\\.)*')"
        r"_[A-Z]\w*(?:\((?:[^()]|\([^()]*\))*\))?"
    )
    _RUNTIME_FILTER_ID = re.compile(r"_runtime_filter_\d+")
    _COMPUTED_ACTION = re.compile(r"^(?:COLUMN|FUNCTION|ALIAS|ARRAY JOIN)\b")
    _UNNAMED_CONSTANT = re.compile(r"^COLUMN (?:-?\d|'|_CAST\()")
    _ACTION_SLOT = re.compile(r" ::? \d+(?=[,)\s]|$)")
    _RESULT_SLOT = re.compile(r" : (\d+)$")
    _ACTION_TYPE = re.compile(r"Const\(.*?\) -> | [A-Z]\w*(?:\((?:[^()]|\((?:[^()]|\([^()]*\))*\))*\))?$")

    def __init__(self):
        super().__init__("clickhouse")

    def _parse_impl(self, query_id: str, explain_output: str) -> QueryPlanDAG:
        if not explain_output or not explain_output.strip():
            raise ValueError("Empty EXPLAIN output")

        parsed_nodes = self._parse_lines(explain_output)
        if not parsed_nodes:
            raise ValueError("No operators found in EXPLAIN output")

        root = self._tree_under_first_root(parsed_nodes, "indent", self._convert_to_logical_operator)
        if any(node["fields"].get("Actions") for node in parsed_nodes):
            root.properties["clickhouse_actions_present"] = True
        return QueryPlanDAG(
            query_id=query_id,
            platform=self.platform_name,
            logical_root=root,
            raw_explain_output=explain_output,
        )

    def _parse_lines(self, explain_output: str) -> list[dict[str, Any]]:
        parsed: list[dict[str, Any]] = []
        aggregates_indent: int | None = None
        functions_indent: int | None = None
        for raw_line in explain_output.splitlines():
            if not raw_line.strip():
                continue
            stripped = raw_line.lstrip()
            indent = len(raw_line) - len(stripped)
            content = self._LITERAL_TYPE.sub(r"\1", stripped.strip())

            if functions_indent is not None:
                if indent > functions_indent + 2:
                    parsed[-1]["functions"].append(content)
                    continue
                functions_indent = None
            if aggregates_indent is not None:
                if indent > aggregates_indent + 2:
                    if indent == aggregates_indent + 4:
                        parsed[-1]["aggregates"].append(content)
                    continue
                aggregates_indent = None
            if self._ACTION_LINE.match(content):
                if parsed:
                    parsed[-1]["actions"].append(content)
                continue
            detail = self._DETAIL_LINE.match(content)
            if detail and parsed:
                key = detail.group("key") or detail.group("counter")
                if key == "Aggregates":
                    aggregates_indent = indent
                elif key == "Functions":
                    functions_indent = indent
                    parsed[-1]["functions"].append(detail.group("value"))
                elif key:
                    value = detail.group("value") or detail.group("count") or ""
                    parsed[-1]["fields"].setdefault(key, value.strip())
                    if key == "Actions":
                        parsed[-1]["actions"].append(value.strip())
                continue

            paren = re.match(r"^\((?P<inner>[A-Za-z][\w]*)\)$", content)
            if paren:
                name, details = paren.group("inner"), ""
            else:
                match = self._NODE_PATTERN.match(content)
                if match:
                    name = match.group("name")
                    details = (match.group("details") or "").strip()
                else:
                    head = re.match(r"[A-Za-z]\w*", content)
                    name = head.group(0) if head else content.split()[0]
                    details = content[len(name) :].strip()
            parsed.append(
                {
                    "indent": indent,
                    "name": name,
                    "details": details,
                    "fields": {},
                    "actions": [],
                    "aggregates": [],
                    "functions": [],
                }
            )
        return parsed

    def _convert_to_logical_operator(self, node: dict[str, Any]) -> LogicalOperator:
        name = node["name"]
        details = node["details"]
        logical_type = self._map_operator_type(name)
        if logical_type == LogicalOperatorType.PROJECT and self._FILTER_STEP_LABEL.search(details):
            logical_type = LogicalOperatorType.FILTER

        kwargs: dict[str, Any] = {}
        if logical_type == LogicalOperatorType.SCAN:
            table = self._extract_table(details)
            if table:
                kwargs["table_name"] = table
        kwargs.update(self._extract_fields(logical_type, node))

        physical_op = self._create_physical_operator(
            name,
            properties={},
            platform_metadata={"details": details or None},
        )
        return self._create_logical_operator(
            operator_type=logical_type,
            children=[],
            physical_operator=physical_op,
            **kwargs,
        )

    @classmethod
    def _extract_fields(cls, logical_type: LogicalOperatorType, node: dict[str, Any]) -> dict[str, Any]:
        fields = node["fields"]
        kwargs: dict[str, Any] = {}
        filters = [
            cls._RUNTIME_FILTER_ID.sub("_runtime_filter", fields[key].removesuffix(" (removed)"))
            for key in ("Row level filter column", "Prewhere filter column", "Filter column")
            if key in fields
        ]
        if filters:
            kwargs["filter_expressions"] = filters
        if logical_type in (LogicalOperatorType.PROJECT, LogicalOperatorType.FILTER):
            computed = [
                cls._RUNTIME_FILTER_ID.sub(
                    "_runtime_filter", cls._ACTION_TYPE.sub("", cls._ACTION_SLOT.sub("", action))
                )
                for action in node["actions"]
                if cls._COMPUTED_ACTION.match(action)
            ]
            named = [action for action in computed if not cls._UNNAMED_CONSTANT.match(action)]
            if "Positions" in fields and node["actions"]:
                named.append(f"OUTPUT {', '.join(cls._output_columns(node['actions'], fields['Positions']))}")
            if named:
                kwargs["projection_expressions"] = named

        if logical_type == LogicalOperatorType.JOIN:
            kwargs.update(cls._extract_join_fields(fields))

        keys = split_top_level(fields.get("Keys", ""))
        if logical_type == LogicalOperatorType.LIMIT and "Columns" in fields:
            keys = split_top_level(fields["Columns"])
        if keys:
            kwargs["group_by_keys"] = keys
        aggregates = node["aggregates"] or node["functions"]
        if aggregates:
            kwargs["aggregation_functions"] = aggregates

        sort_description = fields.get("Sort description") or fields.get("Result sort description")
        if sort_description:
            kwargs["sort_keys"] = [sort_key(k) for k in split_top_level(sort_description)]
        limit = fields.get("Limit") or fields.get("Length")
        if limit and limit.isdigit():
            kwargs["limit_count"] = int(limit)
        if fields.get("Offset", "").isdigit():
            kwargs["offset_count"] = int(fields["Offset"])
        return kwargs

    @staticmethod
    def _extract_join_fields(fields: dict[str, str]) -> dict[str, Any]:
        kwargs: dict[str, Any] = {}
        join_type = fields.get("Type")
        strictness = fields.get("Strictness", "ALL")
        if join_type:
            if strictness in _STRICTNESS_JOIN_TYPES:
                kwargs["join_type"] = _STRICTNESS_JOIN_TYPES[strictness]
            elif strictness != "ALL":
                kwargs["join_type"] = f"{strictness} {join_type}".lower()
            else:
                kwargs["join_type"] = _JOIN_TYPES.get(join_type, join_type.lower())
        conditions = [bracketed(c) for c in split_top_level(fields.get("Clauses", ""), ";")]
        if "Residual filter" in fields:
            conditions.append(fields["Residual filter"])
        if "ASOF inequality" in fields:
            conditions.append(f"ASOF inequality: {fields['ASOF inequality']}")
        if conditions:
            kwargs["join_conditions"] = conditions
        if join_type == "RIGHT" and strictness in _STRICTNESS_JOIN_TYPES:
            kwargs["projection_expressions"] = ["right side"]
        return kwargs

    @classmethod
    def _output_columns(cls, actions: list[str], positions: str) -> list[str]:
        columns: dict[str, str] = {}
        for action in actions:
            if slot := cls._RESULT_SLOT.search(action):
                text = cls._ACTION_TYPE.sub("", cls._ACTION_SLOT.sub("", action))
                name = text.removeprefix("COLUMN ") if text.startswith("COLUMN ") else text.rpartition(" -> ")[2]
                columns[slot.group(1)] = cls._RUNTIME_FILTER_ID.sub("_runtime_filter", name)
        return [columns.get(position, position) for position in positions.split()]

    @classmethod
    def _map_operator_type(cls, name: str) -> LogicalOperatorType:
        normalized = name.lower().replace(" ", "").replace("_", "")
        for keyword, logical_type in cls._OPERATOR_KEYWORDS:
            if keyword in normalized:
                return logical_type
        return LogicalOperatorType.OTHER

    @staticmethod
    def _extract_table(details: str) -> str | None:
        if not details:
            return None
        dotted = re.search(r"\b([A-Za-z_]\w*\.[A-Za-z_][\w.]*)", details)
        if dotted:
            return dotted.group(1)
        bare = re.fullmatch(r"\s*([A-Za-z_]\w*)\s*", details)
        return bare.group(1) if bare else None
