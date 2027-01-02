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


class QuestDBQueryPlanParser(QueryPlanParser):
    FIELDS_NOT_PRINTED: tuple[str, ...] = ()

    _DETAIL_RE = re.compile(r"^(\w+):\s*(.*)$")
    _INLINE_ATTRIBUTE_RE = re.compile(r"\s\w+:")
    _LIST_KEYS = ("keys", "keyFunctions", "values", "functions", "orderedFunctions", "unorderedFunctions")
    _ORDER_SENSITIVE_AGGREGATE_RE = re.compile(r"\b(?:first|last|string_agg|array_agg)\w*\(")
    _JOIN_TYPE_WORDS: tuple[tuple[str, JoinType | str], ...] = (
        ("full", JoinType.FULL),
        ("right", JoinType.RIGHT),
        ("left", JoinType.LEFT),
        ("cross", JoinType.CROSS),
        ("asof", "asof"),
        ("lt", "lt"),
        ("splice", "splice"),
    )
    _DISTINCT_SET_OPERATIONS = {
        "Union": "UnionDistinct",
        "Except": LogicalOperatorType.EXCEPT,
        "Intersect": LogicalOperatorType.INTERSECT,
        "Except All": "ExceptAll",
        "Intersect All": "IntersectAll",
    }

    _OPERATOR_KEYWORDS: tuple[tuple[str, LogicalOperatorType], ...] = (
        ("frameforwardscan", LogicalOperatorType.SCAN),
        ("framebackwardscan", LogicalOperatorType.SCAN),
        ("intervalforwardscan", LogicalOperatorType.SCAN),
        ("intervalbackwardscan", LogicalOperatorType.SCAN),
        ("rowforwardscan", LogicalOperatorType.SCAN),
        ("rowbackwardscan", LogicalOperatorType.SCAN),
        ("dataframe", LogicalOperatorType.SCAN),
        ("pageframe", LogicalOperatorType.SCAN),
        ("indexscan", LogicalOperatorType.SCAN),
        ("scan", LogicalOperatorType.SCAN),
        ("hashjoin", LogicalOperatorType.JOIN),
        ("asofjoin", LogicalOperatorType.JOIN),
        ("splicejoin", LogicalOperatorType.JOIN),
        ("nestedloopjoin", LogicalOperatorType.JOIN),
        ("crossjoin", LogicalOperatorType.JOIN),
        ("join", LogicalOperatorType.JOIN),
        ("groupby", LogicalOperatorType.AGGREGATE),
        ("sampleby", LogicalOperatorType.AGGREGATE),
        ("count", LogicalOperatorType.AGGREGATE),
        ("filter", LogicalOperatorType.FILTER),
        ("topk", LogicalOperatorType.SORT),
        ("sort", LogicalOperatorType.SORT),
        ("orderby", LogicalOperatorType.SORT),
        ("limit", LogicalOperatorType.LIMIT),
        ("union", LogicalOperatorType.UNION),
        ("except", LogicalOperatorType.EXCEPT),
        ("intersect", LogicalOperatorType.INTERSECT),
        ("window", LogicalOperatorType.WINDOW),
        ("distinct", LogicalOperatorType.OTHER),
        ("virtualrecord", LogicalOperatorType.PROJECT),
        ("selectedrecord", LogicalOperatorType.PROJECT),
        ("select", LogicalOperatorType.PROJECT),
    )

    _FRAME_SCAN_ROOTS = ("pageframe", "dataframe")

    def __init__(self):
        super().__init__("questdb")

    def _parse_impl(self, query_id: str, explain_output: str) -> QueryPlanDAG:
        self._require_plan_text(explain_output)

        parsed_lines = self._parse_lines(explain_output)
        if not parsed_lines:
            raise ValueError("No operators found in EXPLAIN output")

        raw_root = self._build_raw_tree(parsed_lines)
        if raw_root is None:
            raise ValueError("Could not determine root operator")

        root = self._convert_raw(raw_root)
        return QueryPlanDAG(
            query_id=query_id,
            platform=self.platform_name,
            logical_root=root,
            raw_explain_output=explain_output,
        )

    def _parse_lines(self, explain_output: str) -> list[dict[str, Any]]:
        parsed: list[dict[str, Any]] = []
        for raw_line in explain_output.splitlines():
            stripped = raw_line.strip()
            if not stripped:
                continue
            if stripped == "QUERY PLAN":
                continue
            indent = len(raw_line) - len(raw_line.lstrip())
            is_operator = stripped[0].isupper()
            parsed.append({"indent": indent, "content": stripped, "is_operator": is_operator})
        return parsed

    def _build_raw_tree(self, parsed_lines: list[dict[str, Any]]) -> dict[str, Any] | None:
        root: dict[str, Any] | None = None
        stack: list[dict[str, Any]] = []

        for line in parsed_lines:
            indent = line["indent"]
            if line["is_operator"]:
                node = {"content": line["content"], "indent": indent, "details": [], "children": []}
                while stack and stack[-1]["indent"] >= indent:
                    stack.pop()
                if not stack:
                    if root is None:
                        root = node
                    else:
                        root["children"].append(node)
                else:
                    stack[-1]["children"].append(node)
                stack.append(node)
            else:
                parent = next((op for op in reversed(stack) if op["indent"] < indent), None)
                if parent is None and stack:
                    parent = stack[-1]
                if parent is not None:
                    parent["details"].append(line["content"])
        return root

    def _convert_raw(self, raw: dict[str, Any], ordered: bool = True) -> LogicalOperator:
        content = raw["content"]
        logical_type = self._map_operator_type(content)
        kwargs: dict[str, Any] = {}

        details = raw["details"]
        scan_lines = [content]
        frame_scan = self._is_frame_scan(raw)
        properties: dict[str, Any] = {}

        if frame_scan:
            if indexed := [
                match.group(1)
                for c in raw["children"]
                if (match := re.match(r"(?:async )?index .*?\bon:\s*(\w+)", c["content"], re.IGNORECASE))
            ]:
                properties["index_name"] = ", ".join(sorted(indexed))
            table = next((t for t in (self._extract_table(c["content"]) for c in raw["children"]) if t), None)
            details = details + [detail for child in raw["children"] for detail in child["details"]]
            scan_lines += [child["content"] for child in raw["children"]]
        else:
            table = self._extract_table(content) if logical_type == LogicalOperatorType.SCAN else None
        if table:
            kwargs["table_name"] = table
        kwargs.update(self._extract_fields(content, logical_type, details))
        children: list[LogicalOperator] = []
        if not frame_scan:
            children = [
                self._convert_raw(child, self._input_order_matters(content, logical_type, kwargs, index, ordered))
                for index, child in enumerate(raw["children"])
            ]
        if ordered and logical_type == LogicalOperatorType.SCAN:
            if any("backward scan" in line.lower() for line in scan_lines):
                kwargs["sort_keys"] = [{"expr": "scan", "direction": "DESC"}]

        physical_op = self._create_physical_operator(
            content.split()[0] if content.split() else content,
            properties=properties,
            platform_metadata={"details": "; ".join(details) or None},
        )
        operator = self._create_logical_operator(
            operator_type=logical_type,
            children=children,
            physical_operator=physical_op,
            **kwargs,
        )
        operator.operator_type = self._DISTINCT_SET_OPERATIONS.get(content, operator.operator_type)
        return operator

    @classmethod
    def _input_order_matters(
        cls, content: str, logical_type: LogicalOperatorType, fields: dict[str, Any], index: int, ordered: bool
    ) -> bool:
        name = cls._operator_name(content)
        if logical_type in (LogicalOperatorType.LIMIT, LogicalOperatorType.WINDOW):
            return True
        if logical_type != LogicalOperatorType.SORT and "limit_count" in fields:
            return True
        if "sample by" in name or "latest" in name:
            return True
        if any(cls._ORDER_SENSITIVE_AGGREGATE_RE.search(item) for item in fields.get("aggregation_functions", [])):
            return True
        if logical_type in (LogicalOperatorType.SORT, LogicalOperatorType.AGGREGATE):
            return False
        if logical_type == LogicalOperatorType.JOIN:
            return ordered and index == 0
        return ordered

    def _extract_fields(self, content: str, logical_type: LogicalOperatorType, details: list[str]) -> dict[str, Any]:
        fields: dict[str, Any] = {}
        filters: list[str] = []

        inline = content.partition(" filter: ")[2]
        if inline:
            filters.append(inline)
        if logical_type == LogicalOperatorType.JOIN:
            fields["join_type"] = self._classify_join_type(content)
        if content == "Count":
            fields["aggregation_functions"] = ["count(*)"]
        fields.update(self._extract_limit(content))

        for detail in details:
            match = self._DETAIL_RE.match(detail)
            if not match:
                continue
            key, value = match.groups()
            if key in ("filter", "symbolFilter"):
                if value and value != "null":
                    filters.append(value)
            elif key == "intervals":
                filters.append(f"intervals: {value}")
            elif key == "condition" and value:
                fields["join_conditions"] = [value]
            elif key == "limit" and value.lstrip("-").isdigit():
                fields["limit_count"] = int(value)
            elif key in self._LIST_KEYS:
                inner = bracket_content(value)
                if items := split_top_level(inner) if inner is not None else []:
                    self._add_list(fields, logical_type, key, items)

        if key_functions := fields.pop("key_functions", None):
            fields["group_by_keys"] = fields.get("group_by_keys", []) + key_functions
        if filters:
            fields["filter_expressions"] = filters
        return fields

    @staticmethod
    def _add_list(fields: dict[str, Any], logical_type: LogicalOperatorType, key: str, items: list[str]) -> None:
        if key == "keys" and logical_type == LogicalOperatorType.SORT:
            fields["sort_keys"] = [sort_key(item) for item in items]
        elif key == "keys":
            fields["group_by_keys"] = items
        elif key == "keyFunctions":
            fields["key_functions"] = items
        elif key == "functions":
            fields["projection_expressions"] = items
        else:
            fields.setdefault("aggregation_functions", []).extend(items)

    @staticmethod
    def _extract_limit(content: str) -> dict[str, int]:
        match = re.search(r"\bleft: (-?\d+) right: (-?\d+)", content)
        if not match:
            match = re.search(r"\blo: (-?\d+) hi: (-?\d+)", content)
        if match:
            low, high = int(match.group(1)), int(match.group(2))
            return {"offset_count": low, "limit_count": high - low}
        match = re.search(r"^Limit value: (-?\d+)|\blo: (-?\d+)", content)
        return {"limit_count": int(match.group(1) or match.group(2))} if match else {}

    def _classify_join_type(self, content: str) -> JoinType | str:
        words = self._operator_name(content).split()
        for word, join_type in self._JOIN_TYPE_WORDS:
            if word in words:
                return join_type
        return JoinType.INNER

    @classmethod
    def _is_frame_scan(cls, raw: dict[str, Any]) -> bool:
        if not raw["content"].lower().startswith(cls._FRAME_SCAN_ROOTS) or not raw["children"]:
            return False
        return all(
            not child["children"] and cls._map_operator_type(child["content"]) == LogicalOperatorType.SCAN
            for child in raw["children"]
        )

    @classmethod
    def _operator_name(cls, content: str) -> str:
        return cls._INLINE_ATTRIBUTE_RE.split(content, maxsplit=1)[0].lower()

    @classmethod
    def _map_operator_type(cls, content: str) -> LogicalOperatorType:
        compact = cls._operator_name(content).replace(" ", "").replace("_", "")
        for keyword, logical_type in cls._OPERATOR_KEYWORDS:
            if keyword in compact:
                return logical_type
        return LogicalOperatorType.OTHER

    @staticmethod
    def _extract_table(content: str) -> str | None:
        if content.lower().startswith(("index", "async index")):
            return None
        match = re.search(r"\bon:\s*([A-Za-z_][\w.]*)", content)
        return match.group(1) if match else None


__all__ = ["QuestDBQueryPlanParser"]
