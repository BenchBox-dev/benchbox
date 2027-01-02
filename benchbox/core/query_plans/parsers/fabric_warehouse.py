from __future__ import annotations

import logging
import re
from typing import Any

from benchbox.core.query_plans.parsers.base import QueryPlanParser
from benchbox.core.query_plans.parsers.text import bracket_content, sort_key, split_top_level
from benchbox.core.results.query_plan_models import (
    JoinType,
    LogicalOperator,
    LogicalOperatorType,
    QueryPlanDAG,
)

logger = logging.getLogger(__name__)

_CONNECTOR = "|--"
_OBJECT_RE = re.compile(r"OBJECT:\(([^)]+)\)", re.IGNORECASE)
_CLAUSE_RE = re.compile(r"\b([A-Z][A-Z -]*):(?=\()")
_TOP_SORT_RE = re.compile(r"^TOP (\d+)\b")
_DATABASE_PREFIX_RE = re.compile(r"(?<!\.)\[[^\]]+\]\.(?=\[[^\]]+\]\.\[[^\]]+\]\.\[)")


class FabricWarehouseQueryPlanParser(QueryPlanParser):
    _OPERATOR_KEYWORDS: tuple[tuple[str, LogicalOperatorType], ...] = (
        ("indexseek", LogicalOperatorType.SCAN),
        ("indexscan", LogicalOperatorType.SCAN),
        ("tablescan", LogicalOperatorType.SCAN),
        ("clusteredindexscan", LogicalOperatorType.SCAN),
        ("ridlookup", LogicalOperatorType.SCAN),
        ("keylookup", LogicalOperatorType.SCAN),
        ("columnstoreindexscan", LogicalOperatorType.SCAN),
        ("scan", LogicalOperatorType.SCAN),
        ("nestedloops", LogicalOperatorType.JOIN),
        ("mergejoin", LogicalOperatorType.JOIN),
        ("streamaggregate", LogicalOperatorType.AGGREGATE),
        ("aggregate", LogicalOperatorType.AGGREGATE),
        ("sort", LogicalOperatorType.SORT),
        ("top", LogicalOperatorType.LIMIT),
        ("filter", LogicalOperatorType.FILTER),
        ("computescalar", LogicalOperatorType.PROJECT),
        ("project", LogicalOperatorType.PROJECT),
        ("concatenation", LogicalOperatorType.UNION),
        ("merge", LogicalOperatorType.JOIN),
    )

    def __init__(self):
        super().__init__("fabric_warehouse")

    def _parse_impl(self, query_id: str, explain_output: str) -> QueryPlanDAG:
        if not explain_output or not explain_output.strip():
            raise ValueError("Empty SHOWPLAN_TEXT output")

        parsed = self._parse_lines(explain_output)
        if not parsed:
            raise ValueError("No operators found in SHOWPLAN_TEXT output")

        root = self._tree_from_last_root(parsed, "depth", self._convert)
        self._mark_backward_scans(root, ordered=True)
        return QueryPlanDAG(
            query_id=query_id,
            platform=self.platform_name,
            logical_root=root,
            raw_explain_output=explain_output,
        )

    @classmethod
    def _mark_backward_scans(cls, operator: LogicalOperator, ordered: bool) -> None:
        physical = operator.physical_operator
        name = physical.operator_type.lower() if physical else ""
        args = (physical.platform_metadata.get("arguments") if physical else None) or ""
        if ordered and operator.operator_type == LogicalOperatorType.SCAN and "ORDERED BACKWARD" in args:
            operator.sort_keys = [{"expr": "scan", "direction": "DESC"}]
        if "sort" in name:
            ordered = False
        elif operator.operator_type == LogicalOperatorType.LIMIT or any(
            word in name for word in ("segment", "sequence project", "window")
        ):
            ordered = True
        elif "hash match" in name or ("parallelism" in name and "ORDER BY:" not in args):
            ordered = False
        for child in operator.children:
            cls._mark_backward_scans(child, ordered)

    def _parse_lines(self, explain_output: str) -> list[dict[str, Any]]:
        parsed: list[dict[str, Any]] = []
        for raw in explain_output.splitlines():
            idx = raw.find(_CONNECTOR)
            if idx < 0:
                continue
            content = raw[idx + len(_CONNECTOR) :].strip()
            if not content:
                continue
            name = content.split("(", 1)[0].strip()
            args = ""
            if "(" in content:
                args = content[content.find("(") + 1 : content.rfind(")")] if ")" in content else ""
            parsed.append({"depth": idx, "operator": name, "args": args})
        return parsed

    def _convert(self, node: dict[str, Any]) -> LogicalOperator:
        operator_str = node["operator"]
        args = node["args"]
        logical_type = self._map_operator_type(operator_str, args)

        kwargs: dict[str, Any] = {}
        if logical_type == LogicalOperatorType.SCAN:
            table = self._extract_table(args)
            if table:
                kwargs["table_name"] = table
        elif logical_type == LogicalOperatorType.JOIN:
            kwargs["join_type"] = self._classify_join_type(args)
        kwargs.update(self._clause_fields(logical_type, args))
        if kwargs.get("join_type") in (JoinType.SEMI, JoinType.ANTI) and "right" in args.split(",", 1)[0].lower():
            kwargs["projection_expressions"] = ["right side", *kwargs.get("projection_expressions", [])]

        physical_op = self._create_physical_operator(
            operator_str or "Unknown",
            properties={},
            platform_metadata={"arguments": args or None},
        )
        return self._create_logical_operator(
            operator_type=logical_type,
            children=[],
            physical_operator=physical_op,
            **kwargs,
        )

    @staticmethod
    def _clauses(args: str) -> list[tuple[str, str]]:
        clauses: list[tuple[str, str]] = []
        position = 0
        while match := _CLAUSE_RE.search(args, position):
            content = bracket_content(args, match.end())
            if content is None:
                raise ValueError(f"Unbalanced {match.group(1)} clause in SHOWPLAN_TEXT output")
            position = match.end() + len(content) + 2
            if args.startswith("=(", position) and (other := bracket_content(args, position + 1)) is not None:
                position += len(other) + 3
                content = f"{content}={other}"
            clauses.append((match.group(1), content))
        return clauses

    @classmethod
    def _clause_fields(cls, logical_type: LogicalOperatorType, args: str) -> dict[str, Any]:
        fields: dict[str, Any] = {}
        if top := _TOP_SORT_RE.match(args):
            fields["limit_count"] = int(top.group(1))
        for name, content in cls._clauses(_DATABASE_PREFIX_RE.sub("", args)):
            count = content.strip("()")
            if name == "OBJECT":
                continue
            if name == "ORDER BY":
                fields["sort_keys"] = [sort_key(key) for key in split_top_level(content)]
            elif name == "GROUP BY" or (name == "HASH" and logical_type == LogicalOperatorType.AGGREGATE):
                fields["group_by_keys"] = split_top_level(content)
            elif name == "DEFINE":
                target = (
                    "aggregation_functions"
                    if logical_type == LogicalOperatorType.AGGREGATE
                    else "projection_expressions"
                )
                fields[target] = split_top_level(content)
            elif name in ("TOP EXPRESSION", "OFFSET EXPRESSION") and count.isdigit():
                fields["limit_count" if name == "TOP EXPRESSION" else "offset_count"] = int(count)
            else:
                target = "join_conditions" if logical_type == LogicalOperatorType.JOIN else "filter_expressions"
                fields.setdefault(target, []).append(f"{name}:({content})")
        return fields

    @classmethod
    def _map_operator_type(cls, operator: str, args: str) -> LogicalOperatorType:
        normalized = operator.lower().replace(" ", "").replace("_", "")
        if "hashmatch" in normalized:
            first_arg = args.split(",", 1)[0].lower()
            if "join" in first_arg or "semi" in first_arg or "anti" in first_arg:
                return LogicalOperatorType.JOIN
            return LogicalOperatorType.AGGREGATE
        for keyword, logical_type in cls._OPERATOR_KEYWORDS:
            if keyword in normalized:
                return logical_type
        return LogicalOperatorType.OTHER

    @staticmethod
    def _extract_table(args: str) -> str | None:
        match = _OBJECT_RE.search(args)
        if not match:
            return None
        parts = re.findall(r"\[([^\]]+)\]", match.group(1))
        if not parts:
            return match.group(1).strip()
        if len(parts) >= 3:
            return ".".join(parts[1:3])
        return ".".join(parts)

    @staticmethod
    def _classify_join_type(args: str) -> JoinType:
        declared = args.split(",", 1)[0].lower()
        for keyword, join_type in (
            ("anti", JoinType.ANTI),
            ("semi", JoinType.SEMI),
            ("left", JoinType.LEFT),
            ("right", JoinType.RIGHT),
            ("full", JoinType.FULL),
        ):
            if keyword in declared:
                return join_type
        return JoinType.INNER
