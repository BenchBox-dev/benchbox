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


class SingleStoreQueryPlanParser(QueryPlanParser):
    _OPERATOR_KEYWORDS: tuple[tuple[str, LogicalOperatorType], ...] = (
        ("orderedcolumnstorescan", LogicalOperatorType.SCAN),
        ("columnstorescan", LogicalOperatorType.SCAN),
        ("indexrangescan", LogicalOperatorType.SCAN),
        ("indexseek", LogicalOperatorType.SCAN),
        ("tablescan", LogicalOperatorType.SCAN),
        ("nestedloopjoin", LogicalOperatorType.JOIN),
        ("hashjoin", LogicalOperatorType.JOIN),
        ("mergejoin", LogicalOperatorType.JOIN),
        ("join", LogicalOperatorType.JOIN),
        ("hashgroupby", LogicalOperatorType.AGGREGATE),
        ("streaminggroupby", LogicalOperatorType.AGGREGATE),
        ("groupby", LogicalOperatorType.AGGREGATE),
        ("aggregate", LogicalOperatorType.AGGREGATE),
        ("topsort", LogicalOperatorType.SORT),
        ("sort", LogicalOperatorType.SORT),
        ("top", LogicalOperatorType.LIMIT),
        ("limit", LogicalOperatorType.LIMIT),
        ("filter", LogicalOperatorType.FILTER),
        ("project", LogicalOperatorType.PROJECT),
        ("window", LogicalOperatorType.WINDOW),
        ("union", LogicalOperatorType.UNION),
        ("gathermerge", LogicalOperatorType.OTHER),
        ("gather", LogicalOperatorType.OTHER),
        ("repartition", LogicalOperatorType.OTHER),
        ("broadcast", LogicalOperatorType.OTHER),
        ("shuffle", LogicalOperatorType.OTHER),
    )

    _PREFIX_RE = re.compile(r"^((?:\|---|\+---|\|   |\|--|    )*)(.*)$")
    _BLOCK_START_SUFFIXES = ("|---", "+---", "|--")
    _NOTICE_RE = re.compile(r"^(?:WARNING\b|See\s+https?://)")
    _JOIN_TYPE_RE = re.compile(r"\btype:\s*(\w+)|\[(INNER|LEFT|RIGHT|FULL|CROSS|SEMI|ANTI)[A-Z ]*\]")
    _JOIN_ON_RE = re.compile(r"\]\s+ON\s+(.+?)(?:\s+est_\w+:.*)?$")
    _REMOTE_ALIAS_RE = re.compile(r"\balias:(remote_\d+)\b")
    _SCAN_ALIAS_RE = re.compile(r"Scan (?:\w+\.)*(\w+) AS (\w+)_(\d{1,2})\b")

    def __init__(self):
        super().__init__("singlestore")

    def _parse_impl(self, query_id: str, explain_output: str) -> QueryPlanDAG:
        self._require_plan_text(explain_output)

        parsed_nodes = self._parse_lines(self._renumber_aliases(explain_output))
        if not parsed_nodes:
            raise ValueError("No operators found in EXPLAIN output")

        root = self._build_tree(parsed_nodes)
        if root is not None:
            self._attach_probe_conditions(root)
        if root is None:
            raise ValueError("Could not determine root operator")
        return QueryPlanDAG(
            query_id=query_id,
            platform=self.platform_name,
            logical_root=root,
            raw_explain_output=explain_output,
        )

    @classmethod
    def _renumber_aliases(cls, text: str) -> str:
        found = [(match.start(1), match[1]) for match in cls._REMOTE_ALIAS_RE.finditer(text)]
        for match in cls._SCAN_ALIAS_RE.finditer(text):
            table, source, number = match.groups()
            if source in ("remote", table) or re.search(rf"\balias:{source}\b|(?<!Scan)[\[( ]{source}\.", text):
                found.append((match.start(2), f"{source}_{number}"))
        if not found:
            return text
        ordered = dict.fromkeys(name for _, name in sorted(found))
        names = {name: f"{name.rsplit('_', 1)[0]}#{number}" for number, name in enumerate(ordered, 1)}
        generated = "|".join(map(re.escape, names))
        pattern = (
            rf"""(?P<quoted>'[^'\n]*'|"[^"\n]*"|`[^`\n]*`)"""
            rf"|(?P<position>\balias:|Scan [\w.]+ AS )(?P<alias>{generated})\b"
            rf"|(?<![\w.])(?P<qualifier>{generated})(?=\.)"
        )

        def replace(match: re.Match[str]) -> str:
            if match["quoted"]:
                return match["quoted"]
            if match["alias"]:
                return match["position"] + names[match["alias"]]
            return names[match["qualifier"]]

        return re.sub(pattern, replace, text)

    def _parse_lines(self, explain_output: str) -> list[dict[str, Any]]:
        parsed: list[dict[str, Any]] = []
        for raw_line in explain_output.splitlines():
            if not raw_line.strip():
                continue
            line = raw_line.rstrip()
            stripped = line.strip()
            if stripped.startswith("|") and stripped.endswith("|") and ("---" not in stripped):
                line = stripped[1:-1]
            elif stripped.startswith("+") and set(stripped) <= {"+", "-"}:
                continue
            if line.strip() in ("EXPLAIN", "QUERY PLAN") or self._NOTICE_RE.match(line.strip()):
                continue
            line = re.sub(r"\| (?!-)", "|   ", line)
            prefix, rest = self._PREFIX_RE.match(line).groups()
            rest = rest.strip()
            if not rest or not rest[0].isalpha():
                continue
            depth = len(prefix) // 4
            parsed.append({"depth": depth, "content": rest, "block_start": prefix.endswith(self._BLOCK_START_SUFFIXES)})
        return parsed

    def _build_tree(self, parsed_nodes: list[dict[str, Any]]) -> LogicalOperator | None:
        root: LogicalOperator | None = None
        last_at_depth: dict[int, LogicalOperator] = {}

        for node in parsed_nodes:
            depth = node["depth"]
            logical_op = self._convert_to_logical_operator(node["content"])

            if depth == 0 or not node["block_start"]:
                parent = last_at_depth.get(depth) or last_at_depth.get(depth - 1)
            else:
                parent = last_at_depth.get(depth - 1)
            if parent is None:
                if root is None:
                    root = logical_op
                else:
                    root.children.append(logical_op)
            else:
                parent.children.append(logical_op)

            last_at_depth[depth] = logical_op
            for deeper in [d for d in last_at_depth if d > depth]:
                del last_at_depth[deeper]

        return root

    def _convert_to_logical_operator(self, content: str) -> LogicalOperator:
        name_match = re.match(r"([A-Za-z][\w]*)", content)
        name = name_match.group(1) if name_match else content
        logical_type = self._map_operator_type(name)

        kwargs: dict[str, Any] = {}
        if logical_type == LogicalOperatorType.SCAN:
            table = self._extract_table(content)
            if table:
                kwargs["table_name"] = table
        elif logical_type == LogicalOperatorType.JOIN:
            kwargs["join_type"] = self._classify_join_type(content)
            condition = self._extract_join_condition(content)
            if condition:
                kwargs["join_conditions"] = [condition]
        elif logical_type == LogicalOperatorType.PROJECT:
            if expressions := split_top_level(bracket_content(content) or ""):
                kwargs["projection_expressions"] = expressions
        elif logical_type == LogicalOperatorType.FILTER:
            condition = bracket_content(content)
            if condition:
                kwargs["filter_expressions"] = [condition]
        elif logical_type == LogicalOperatorType.AGGREGATE:
            aggregates = split_top_level(self._labelled_list(content, f"{name} ") or "")
            groups = split_top_level(self._labelled_list(content, "groups:") or "")
            if aggregates:
                kwargs["aggregation_functions"] = aggregates
            if groups:
                kwargs["group_by_keys"] = groups
        elif logical_type in (LogicalOperatorType.SORT, LogicalOperatorType.LIMIT):
            limit = self._labelled_list(content, "limit:")
            if limit and limit.strip().isdigit():
                kwargs["limit_count"] = int(limit)
            if logical_type == LogicalOperatorType.SORT:
                keys = re.sub(r"limit:\s*\[[^\]]*\]", "", content)
                items = split_top_level(bracket_content(keys) or "")
                if items:
                    kwargs["sort_keys"] = [sort_key(item) for item in items]

        scan_condition = self._labelled_list(content, "scan:")
        if scan_condition:
            kwargs["filter_expressions"] = [scan_condition]

        index = re.search(r"\bKEY\s+`?([\w$]+)", content)
        physical_op = self._create_physical_operator(
            name,
            properties={"index_name": index.group(1)} if index and logical_type == LogicalOperatorType.SCAN else {},
            platform_metadata={"details": content},
        )
        return self._create_logical_operator(
            operator_type=logical_type,
            children=[],
            physical_operator=physical_op,
            **kwargs,
        )

    @classmethod
    def _map_operator_type(cls, name: str) -> LogicalOperatorType:
        normalized = name.lower().replace(" ", "").replace("_", "")
        for keyword, logical_type in cls._OPERATOR_KEYWORDS:
            if keyword in normalized:
                return logical_type
        return LogicalOperatorType.OTHER

    @staticmethod
    def _extract_table(content: str) -> str | None:
        match = re.match(r"[A-Za-z][\w]*\s+([A-Za-z_][\w.]*)", content)
        return match.group(1) if match else None

    @staticmethod
    def _labelled_list(content: str, label: str) -> str | None:
        start = content.find(f"{label}[")
        return bracket_content(content, start + len(label)) if start >= 0 else None

    def _classify_join_type(self, content: str) -> JoinType | str:
        match = self._JOIN_TYPE_RE.search(content)
        if not match:
            return JoinType.INNER
        native = (match.group(1) or match.group(2)).lower()
        return JoinType(native) if native in {member.value for member in JoinType} else native

    def _extract_join_condition(self, content: str) -> str | None:
        if match := self._JOIN_ON_RE.search(content):
            return match.group(1)
        condition = self._labelled_list(content, "condition:")
        if condition:
            return condition
        bracketed = bracket_content(content)
        return bracketed if bracketed and not self._JOIN_TYPE_RE.search(content) else None

    def _attach_probe_conditions(self, node: LogicalOperator) -> None:
        if node.operator_type == LogicalOperatorType.JOIN:
            for child in node.children:
                physical = child.physical_operator
                if physical and physical.operator_type == "HashTableProbe":
                    condition = bracket_content(physical.platform_metadata["details"])
                    if condition:
                        node.join_conditions = (node.join_conditions or []) + [condition]
        for child in node.children:
            self._attach_probe_conditions(child)


__all__ = ["SingleStoreQueryPlanParser"]
