from __future__ import annotations

import logging
import re
from typing import Any

from benchbox.core.query_plans.parsers.base import QueryPlanParser
from benchbox.core.query_plans.parsers.text import NULLS_EQUAL, bracketed, sort_key, split_top_level
from benchbox.core.results.query_plan_models import (
    JoinType,
    LogicalOperator,
    LogicalOperatorType,
    QueryPlanDAG,
)

logger = logging.getLogger(__name__)


class DatabendQueryPlanParser(QueryPlanParser):
    _OPERATOR_KEYWORDS: tuple[tuple[str, LogicalOperatorType], ...] = (
        ("constanttablescan", LogicalOperatorType.SCAN),
        ("ctescan", LogicalOperatorType.SCAN),
        ("tablescan", LogicalOperatorType.SCAN),
        ("readdatasource", LogicalOperatorType.SCAN),
        ("scan", LogicalOperatorType.SCAN),
        ("hashjoin", LogicalOperatorType.JOIN),
        ("rangejoin", LogicalOperatorType.JOIN),
        ("join", LogicalOperatorType.JOIN),
        ("finalaggregator", LogicalOperatorType.AGGREGATE),
        ("aggregatortransform", LogicalOperatorType.AGGREGATE),
        ("aggregatefinal", LogicalOperatorType.AGGREGATE),
        ("aggregatepartial", LogicalOperatorType.AGGREGATE),
        ("aggregateexpand", LogicalOperatorType.AGGREGATE),
        ("aggregat", LogicalOperatorType.AGGREGATE),
        ("filter", LogicalOperatorType.FILTER),
        ("sortingtransform", LogicalOperatorType.SORT),
        ("sort", LogicalOperatorType.SORT),
        ("limit", LogicalOperatorType.LIMIT),
        ("rowfetch", LogicalOperatorType.OTHER),
        ("evalscalar", LogicalOperatorType.PROJECT),
        ("projectset", LogicalOperatorType.PROJECT),
        ("projection", LogicalOperatorType.PROJECT),
        ("project", LogicalOperatorType.PROJECT),
        ("window", LogicalOperatorType.WINDOW),
        ("unionall", LogicalOperatorType.UNION),
        ("union", LogicalOperatorType.UNION),
        ("exchangesource", LogicalOperatorType.OTHER),
        ("exchangesink", LogicalOperatorType.OTHER),
        ("exchange", LogicalOperatorType.OTHER),
    )

    _MARKER_RE = re.compile(r"├──|└──")
    _PUSHED_FILTER_RE = re.compile(r"filters:\s*\[(.*)\],\s*limit:")
    _PUSHED_LIMIT_RE = re.compile(r"\], limit: (\d+)\]$")
    _COLUMN_ID_RE = re.compile(r"""('[^'\n]*'|"[^"\n]*")|([^\s(\[,'"]*) \(#(\d+)\)""")
    _RIGHT_SIDE_RE = re.compile(r"right (?:semi|anti|mark|single)", re.IGNORECASE)
    _RANKED_NAME_RE = re.compile(r"#\d+\)?$")
    _TYPED_LITERAL_RE = re.compile(
        r"(?<![\w.])(\d+(?:\.\d+)?)_(?:[ui](?:8|16|32|64)|f(?:32|64)|d(?:64|128|256)\(\d+,\s*\d+\))(?!\w)"
    )
    _OPERATOR_RE = re.compile(r"^[A-Za-z][\w]*(?:\([^)]*\))?$")

    def __init__(self):
        super().__init__("databend")

    def _parse_impl(self, query_id: str, explain_output: str) -> QueryPlanDAG:
        self._require_plan_text(explain_output)

        parsed_lines = self._parse_lines(self._replace_column_ids(explain_output))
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

    @classmethod
    def _replace_column_ids(cls, text: str) -> str:
        ids: dict[str, set[int]] = {}
        for match in cls._COLUMN_ID_RE.finditer(text):
            if match[3]:
                ids.setdefault(match[2], set()).add(int(match[3]))
        ranks = {name: {number: rank for rank, number in enumerate(sorted(found), 1)} for name, found in ids.items()}

        def replace(match: re.Match[str]) -> str:
            if match[1]:
                return match[1]
            if cls._RANKED_NAME_RE.search(match[2]):
                return match[0]
            found = ranks[match[2]]
            return match[2] if len(found) == 1 else f"{match[2]}#{found[int(match[3])]}"

        return cls._COLUMN_ID_RE.sub(replace, text)

    def _parse_lines(self, explain_output: str) -> list[dict[str, Any]]:
        parsed: list[dict[str, Any]] = []
        for raw_line in explain_output.splitlines():
            if not raw_line.strip():
                continue
            marker = self._MARKER_RE.search(raw_line)
            if marker:
                prefix = raw_line[: marker.start()]
                depth = len(prefix) // 4 + 1
                content = raw_line[marker.end() :].strip()
            else:
                depth = 0
                content = raw_line.strip()
            if not content:
                continue
            parsed.append(
                {
                    "depth": depth,
                    "content": content,
                    "is_operator": bool(self._OPERATOR_RE.match(content)),
                }
            )
        return parsed

    def _build_raw_tree(self, parsed_lines: list[dict[str, Any]]) -> dict[str, Any] | None:
        root: dict[str, Any] | None = None
        stack: list[dict[str, Any]] = []

        for line in parsed_lines:
            depth = line["depth"]
            if line["is_operator"]:
                node = {"name": line["content"], "depth": depth, "details": {}, "children": []}
                while stack and stack[-1]["depth"] >= depth:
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
                parent = next((op for op in reversed(stack) if op["depth"] < depth), None)
                if parent is None and stack:
                    parent = stack[-1]
                if parent is not None:
                    key, sep, value = line["content"].partition(":")
                    if sep:
                        parent["details"][key.strip()] = value.strip()
        return root

    def _convert_raw(self, raw: dict[str, Any]) -> LogicalOperator:
        name = raw["name"]
        details = raw["details"]
        logical_type = self._map_operator_type(name)
        children = [self._convert_raw(child) for child in raw["children"]]

        kwargs: dict[str, Any] = {}
        if logical_type == LogicalOperatorType.SCAN:
            table = details.get("table")
            if table:
                kwargs["table_name"] = table
            push_downs = details.get("push downs", "")
            pushed_filter = self._PUSHED_FILTER_RE.search(push_downs)
            if pushed_filter and pushed_filter.group(1).strip():
                kwargs["filter_expressions"] = [pushed_filter.group(1).strip()]
            pushed_limit = self._PUSHED_LIMIT_RE.search(push_downs)
            if pushed_limit:
                kwargs["limit_count"] = int(pushed_limit.group(1))
            kwargs["projection_expressions"] = self._split_list(details.get("output columns", "")) or None
        elif logical_type == LogicalOperatorType.JOIN:
            kwargs = self._join_fields(details)
        elif logical_type == LogicalOperatorType.PROJECT:
            kwargs["projection_expressions"] = self._split_list(details.get("expressions", "")) or None
        else:
            filters = self._split_list(details.get("filters", ""))
            if filters:
                kwargs["filter_expressions"] = filters

        group_by = self._split_list(details.get("group by", ""))
        group_by.extend(self._split_list(details.get("grouping sets", "")))
        if group_by:
            kwargs["group_by_keys"] = group_by
        aggregates = self._split_list(details.get("aggregate functions") or details.get("aggregate function", ""))
        if logical_type == LogicalOperatorType.WINDOW:
            windows = [column for column in self._split_list(details.get("output columns", "")) if " OVER " in column]
            aggregates = windows or aggregates
            if frame := details.get("frame"):
                frame = self._TYPED_LITERAL_RE.sub(r"\1", frame)
                aggregates = [*aggregates, f"frame: {frame}"]
        if aggregates:
            kwargs["aggregation_functions"] = aggregates
        sort_keys = self._split_list(details.get("sort keys", ""))
        if sort_keys:
            kwargs["sort_keys"] = [sort_key(key) for key in sort_keys]
        limit = details.get("limit") or details.get("rank limit", "")
        if limit.isdigit():
            kwargs["limit_count"] = int(limit)
        if details.get("offset", "").isdigit():
            kwargs["offset_count"] = int(details["offset"])

        if logical_type != LogicalOperatorType.SCAN:
            if outputs := sorted(self._split_list(details.get("output columns", ""))):
                kwargs["projection_expressions"] = [*(kwargs.get("projection_expressions") or []), *outputs]

        physical_op = self._create_physical_operator(
            name,
            properties={},
            platform_metadata={"details": details or None},
        )
        return self._create_logical_operator(
            operator_type=logical_type,
            children=children,
            physical_operator=physical_op,
            **kwargs,
        )

    def _join_fields(self, details: dict[str, str]) -> dict[str, Any]:
        kwargs: dict[str, Any] = {"join_type": self._classify_join_type(details)}
        if self._RIGHT_SIDE_RE.search(details.get("join type") or details.get("join", "")):
            kwargs["projection_expressions"] = ["right side"]
        conditions = self._pair_join_keys(details.get("build keys", ""), details.get("probe keys", ""))
        conditions = self._mark_null_safe_keys(conditions, details.get("keys is null equal", ""))
        for key in ("range join conditions", "filters", "other conditions"):
            conditions.extend(self._split_list(details.get(key, "")))
        if conditions:
            kwargs["join_conditions"] = conditions
        return kwargs

    @classmethod
    def _map_operator_type(cls, name: str) -> LogicalOperatorType:
        normalized = name.lower().replace(" ", "").replace("_", "")
        for keyword, logical_type in cls._OPERATOR_KEYWORDS:
            if keyword in normalized:
                return logical_type
        return LogicalOperatorType.OTHER

    @staticmethod
    def _split_list(text: str) -> list[str]:
        return split_top_level(bracketed(text))

    @classmethod
    def _pair_join_keys(cls, build_keys: str, probe_keys: str) -> list[str]:
        build = cls._split_list(build_keys)
        probe = cls._split_list(probe_keys)
        if not build or len(build) != len(probe):
            return []
        return [f"{b} = {p}" for b, p in zip(build, probe, strict=True)]

    @classmethod
    def _mark_null_safe_keys(cls, pairs: list[str], printed: str) -> list[str]:
        flags = cls._split_list(printed)
        if all(flag == "false" for flag in flags):
            return pairs
        if len(flags) != len(pairs) or not set(flags) <= {"true", "false"}:
            return [*pairs, f"keys is null equal: {printed}"]
        return [f"{pair} {NULLS_EQUAL}" if flag == "true" else pair for pair, flag in zip(pairs, flags, strict=True)]

    def _classify_join_type(self, details: dict[str, str]) -> JoinType | None:
        join_type = details.get("join type") or details.get("join")
        if join_type:
            return self._harmonize_join_type(join_type)
        return JoinType.INNER


__all__ = ["DatabendQueryPlanParser"]
