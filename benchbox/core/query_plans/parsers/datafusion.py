from __future__ import annotations

import logging
import re
from typing import Any

from benchbox.core.query_plans.parsers.base import QueryPlanParser, strip_estimates
from benchbox.core.results.query_plan_models import (
    JoinType,
    LogicalOperator,
    LogicalOperatorType,
    QueryPlanDAG,
)

logger = logging.getLogger(__name__)

_DECLARED_JOIN_TYPES: dict[str, JoinType] = {
    "inner": JoinType.INNER,
    "left": JoinType.LEFT,
    "right": JoinType.RIGHT,
    "full": JoinType.FULL,
    "cross": JoinType.CROSS,
    "leftsemi": JoinType.SEMI,
    "rightsemi": JoinType.SEMI,
    "leftanti": JoinType.ANTI,
    "rightanti": JoinType.ANTI,
    "leftmark": JoinType.MARK,
    "rightmark": JoinType.MARK,
}


def _bracketed(details: str, key: str) -> str | None:
    opening = re.search(rf"(?<![A-Za-z0-9_]){key}=\[", details)
    if opening is None:
        return None
    start = opening.end()
    depth = 1
    for index in range(start, len(details)):
        if details[index] == "[":
            depth += 1
        elif details[index] == "]":
            depth -= 1
            if depth == 0:
                content = details[start:index]
                if content.startswith("[") and content.endswith("]"):
                    return content[1:-1]
                return content
    return None


def _split_top_level(text: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    quote = ""
    start = 0
    for index, char in enumerate(text):
        if quote:
            if char == quote:
                quote = ""
        elif char in "\"'":
            quote = char
        elif char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
        elif char == "," and depth == 0:
            parts.append(text[start:index])
            start = index + 1
    parts.append(text[start:])
    return [part.strip() for part in parts if part.strip()]


_FILE_GROUPS_RE = re.compile(r"file_groups=\{[^\[]*\[\[([^\],]+?)(?::\d+\.\.\d+)?[\],]")


class DataFusionQueryPlanParser(QueryPlanParser):
    OPERATOR_MAP = {
        "tablescan": LogicalOperatorType.SCAN,
        "datasourceexec": LogicalOperatorType.SCAN,
        "parquetexec": LogicalOperatorType.SCAN,
        "csvexec": LogicalOperatorType.SCAN,
        "memoryexec": LogicalOperatorType.SCAN,
        "emptymemoryexec": LogicalOperatorType.SCAN,
        "hashjoinexec": LogicalOperatorType.JOIN,
        "nestedloopjoinexec": LogicalOperatorType.JOIN,
        "sortmergejoinexec": LogicalOperatorType.JOIN,
        "crossjoinexec": LogicalOperatorType.JOIN,
        "join": LogicalOperatorType.JOIN,
        "inner join": LogicalOperatorType.JOIN,
        "left join": LogicalOperatorType.JOIN,
        "right join": LogicalOperatorType.JOIN,
        "full join": LogicalOperatorType.JOIN,
        "cross join": LogicalOperatorType.JOIN,
        "aggregateexec": LogicalOperatorType.AGGREGATE,
        "aggregate": LogicalOperatorType.AGGREGATE,
        "sortexec": LogicalOperatorType.SORT,
        "sortpreservingmergeexec": LogicalOperatorType.SORT,
        "sort": LogicalOperatorType.SORT,
        "globalimitexec": LogicalOperatorType.LIMIT,
        "locallimitexec": LogicalOperatorType.LIMIT,
        "limit": LogicalOperatorType.LIMIT,
        "projectionexec": LogicalOperatorType.PROJECT,
        "projection": LogicalOperatorType.PROJECT,
        "filterexec": LogicalOperatorType.FILTER,
        "filter": LogicalOperatorType.FILTER,
        "coalescebatchesexec": LogicalOperatorType.OTHER,
        "windowaggexec": LogicalOperatorType.WINDOW,
        "boundedwindowaggexec": LogicalOperatorType.WINDOW,
        "windowagg": LogicalOperatorType.WINDOW,
        "unionexec": LogicalOperatorType.UNION,
        "interleaveexec": LogicalOperatorType.UNION,
        "union": LogicalOperatorType.UNION,
        "repartitionexec": LogicalOperatorType.OTHER,
        "coalesceexec": LogicalOperatorType.OTHER,
        "coalescepartitionsexec": LogicalOperatorType.OTHER,
        "explainexec": LogicalOperatorType.OTHER,
        "analyzeexec": LogicalOperatorType.OTHER,
        "hashpartitionexec": LogicalOperatorType.OTHER,
        "subqueryscan": LogicalOperatorType.SUBQUERY,
        "subquery": LogicalOperatorType.SUBQUERY,
        "ctescan": LogicalOperatorType.CTE,
    }

    OPERATOR_PATTERN = re.compile(
        r"^\s*(?:\|\s*)?"
        r"(?P<indent>\s*)"
        r"(?P<operator>[A-Za-z][A-Za-z0-9_]*(?:Exec)?)"
        r"(?::\s*(?P<details>.+))?"
        r"\s*$"
    )

    SECTION_PATTERN = re.compile(r"^(logical_plan|physical_plan)\s*\|?\s*(.*)$", re.IGNORECASE)

    METRICS_PATTERN = re.compile(r"metrics=\[([^\]]+)\]")

    def __init__(self):
        super().__init__("datafusion")

    def _parse_impl(self, query_id: str, explain_output: str) -> QueryPlanDAG:
        if not explain_output or not explain_output.strip():
            raise ValueError("Empty EXPLAIN output")

        physical_lines = self._extract_plan_section(explain_output, "physical_plan")
        logical_lines = self._extract_plan_section(explain_output, "logical_plan")

        plan_lines = physical_lines if physical_lines else logical_lines

        if not plan_lines:
            plan_lines = self._extract_raw_plan(explain_output)

        if not plan_lines:
            raise ValueError("No plan found in EXPLAIN output")

        parsed_nodes = self._parse_lines(plan_lines)

        if not parsed_nodes:
            raise ValueError("No operators found in EXPLAIN output")

        self._name_file_scans(parsed_nodes, logical_lines)
        root = self._build_tree(parsed_nodes)

        estimated_cost = None
        estimated_rows = None
        if parsed_nodes and parsed_nodes[0].get("metrics"):
            metrics = parsed_nodes[0]["metrics"]
            estimated_rows = metrics.get("output_rows")

        return QueryPlanDAG(
            query_id=query_id,
            platform=self.platform_name,
            logical_root=root,
            estimated_cost=estimated_cost,
            estimated_rows=estimated_rows,
            raw_explain_output=explain_output,
        )

    def _extract_plan_section(self, explain_output: str, section_name: str) -> list[str]:
        lines = explain_output.strip().split("\n")
        section_lines = []
        in_section = False

        for line in lines:
            section_match = self.SECTION_PATTERN.match(line)
            if section_match:
                current_section = section_match.group(1).lower()
                if current_section == section_name.lower():
                    in_section = True
                    rest = section_match.group(2).strip()
                    if rest:
                        section_lines.append(rest)
                else:
                    in_section = False
            elif in_section:
                pipe_idx = line.find("|")
                if pipe_idx >= 0:
                    content = line[pipe_idx + 1 :]
                    if content.strip():
                        section_lines.append(content)
                elif line.strip():
                    section_lines.append(line)

        return section_lines

    def _extract_raw_plan(self, explain_output: str) -> list[str]:
        lines = []
        for line in explain_output.strip("\n").split("\n"):
            content = line.strip()
            if not content or self.SECTION_PATTERN.match(content):
                continue
            if content.startswith("|"):
                line = line.lstrip()[1:]
            if line.strip():
                lines.append(line.rstrip())
        return lines

    def _parse_lines(self, lines: list[str]) -> list[dict[str, Any]]:
        parsed = []

        for line in lines:
            stripped = line.lstrip()
            indent = len(line) - len(stripped)

            op_match = self.OPERATOR_PATTERN.match(line)
            if op_match:
                operator = op_match.group("operator")
                details = op_match.group("details") or ""
            else:
                parts = stripped.split(":", 1)
                operator = parts[0].strip()
                details = parts[1].strip() if len(parts) > 1 else ""

            if not operator:
                continue

            metrics = {}
            metrics_match = self.METRICS_PATTERN.search(details)
            if metrics_match:
                metrics = self._parse_metrics(metrics_match.group(1))

            node: dict[str, Any] = {
                "indent": indent,
                "operator": operator,
                "details": details,
                "metrics": metrics,
            }

            self._extract_operator_info(node)

            parsed.append(node)

        return parsed

    def _parse_metrics(self, metrics_str: str) -> dict[str, Any]:
        metrics = {}
        for part in metrics_str.split(","):
            part = part.strip()
            if "=" in part:
                key, value = part.split("=", 1)
                key = key.strip()
                value = value.strip()

                try:
                    if "." in value or "µ" in value or "ms" in value:
                        metrics[key] = value
                    else:
                        metrics[key] = int(value)
                except ValueError:
                    metrics[key] = value

        return metrics

    def _extract_operator_info(self, node: dict[str, Any]) -> None:
        details = strip_estimates(node.get("details", ""))
        operator = node.get("operator", "").lower()

        if "scan" in operator or "datasource" in operator or "parquet" in operator:
            self._extract_scan_info(node, details)
        if "join" in operator:
            self._extract_join_info(node, operator, details)
        if "filter" in operator and details:
            node["filter_expression"] = details
        if "sort" in operator:
            self._extract_sort_info(node, details)
        if "projection" in operator:
            self._extract_projection_info(node, details)
        if "aggregate" in operator:
            self._extract_aggregate_info(node, details)
        self._extract_limit_info(node, details)

    @staticmethod
    def _extract_scan_info(node: dict[str, Any], details: str) -> None:
        table_match = re.search(r"^(?:[\w]+\.)*(\w+)(?:\s+projection|\s*$)", details)
        if table_match:
            node["table"] = table_match.group(1)

    @staticmethod
    def _name_file_scans(nodes: list[dict[str, Any]], logical_lines: list[str]) -> None:
        logical_tables = {
            match.group(1) for line in logical_lines if (match := re.search(r"TableScan: (?:\w+\.)*(\w+)", line))
        }
        for node in nodes:
            files = _FILE_GROUPS_RE.search(node["details"])
            if not files:
                continue
            *directories, filename = files.group(1).split("/")
            candidates = [filename.split(".")[0], *directories[-1:]]
            if logical_tables:
                candidates = [name for name in candidates if name in logical_tables]
            if candidates:
                node["table"] = candidates[0]

    @staticmethod
    def _classify_join_type(operator: str, details: str) -> JoinType | str:
        declared = re.search(r"\bjoin_type=(\w+)", details)
        if declared:
            name = declared.group(1).lower()
        elif operator == "crossjoinexec":
            name = "cross"
        else:
            name = operator.removesuffix(" join")
            return _DECLARED_JOIN_TYPES.get(name, JoinType.INNER)
        return _DECLARED_JOIN_TYPES.get(name, name)

    @classmethod
    def _extract_join_info(cls, node: dict[str, Any], operator: str, details: str) -> None:
        node["join_type"] = cls._classify_join_type(operator, details)
        conditions = []
        right_sided = re.search(r"\bjoin_type=(Right(?:Semi|Anti|Mark))\b", details) or re.match(
            r"right(?:semi|anti|mark)\b", operator
        )
        if right_sided:
            conditions.append(right_sided.group(right_sided.lastindex or 0))
        keys = _bracketed(details, "on")
        if keys:
            conditions.append(keys)
        residual = re.search(r"\bfilter=(.+?)(?=,\s*projection=|$)", details, re.IGNORECASE)
        if residual:
            conditions.append(residual.group(1).strip())
        if operator.endswith(" join") and details and "join_type=" not in details:
            conditions.append(details.strip())
        if conditions:
            node["join_conditions"] = conditions

    @staticmethod
    def _extract_sort_info(node: dict[str, Any], details: str) -> None:
        sort_match = re.search(r"\[([^\]]+)\]", details)
        if sort_match:
            node["sort_keys"] = sort_match.group(1)
        elif node["operator"].lower() == "sort" and details:
            node["sort_keys"] = re.sub(r",\s*fetch=\d+$", "", details)

    @staticmethod
    def _extract_projection_info(node: dict[str, Any], details: str) -> None:
        expr_match = re.search(r"expr=\[([^\]]+)\]", details)
        if expr_match:
            node["projection_exprs"] = expr_match.group(1)

    @staticmethod
    def _extract_aggregate_info(node: dict[str, Any], details: str) -> None:
        group_by = _bracketed(details, "gby") or _bracketed(details, "groupBy")
        if group_by:
            node["group_by"] = _split_top_level(group_by)
        aggregates = _bracketed(details, "aggr")
        if aggregates:
            node["aggregates"] = _split_top_level(aggregates)

    @staticmethod
    def _extract_limit_info(node: dict[str, Any], details: str) -> None:
        fetch_match = re.search(r"\b(?:fetch|limit)=(\d+)", details)
        if fetch_match:
            node["limit_count"] = int(fetch_match.group(1))
        skip_match = re.search(r"\bskip=(\d+)", details)
        if skip_match and int(skip_match.group(1)):
            node["offset_count"] = int(skip_match.group(1))

    def _build_tree(self, parsed_nodes: list[dict[str, Any]]) -> LogicalOperator:
        if not parsed_nodes:
            raise ValueError("No nodes to build tree from")

        stack: list[tuple[int, LogicalOperator]] = []

        root: LogicalOperator | None = None

        for node in parsed_nodes:
            logical_op = self._convert_to_logical_operator(node)

            while stack and stack[-1][0] >= node["indent"]:
                stack.pop()

            if not stack:
                root = logical_op
            else:
                parent_indent, parent_op = stack[-1]
                parent_op.children.append(logical_op)

            stack.append((node["indent"], logical_op))

        if root is None:
            raise ValueError("Could not determine root operator")

        return root

    def _convert_to_logical_operator(self, node: dict[str, Any]) -> LogicalOperator:
        operator_str = node["operator"]
        logical_type = self._map_operator_type(operator_str)

        kwargs: dict[str, Any] = {}

        if logical_type == LogicalOperatorType.SCAN:
            if node.get("table"):
                kwargs["table_name"] = node["table"]

        elif logical_type == LogicalOperatorType.JOIN:
            kwargs["join_type"] = node.get("join_type", JoinType.INNER)
            if node.get("join_conditions"):
                kwargs["join_conditions"] = node["join_conditions"]

        elif logical_type == LogicalOperatorType.AGGREGATE:
            if node.get("group_by"):
                kwargs["group_by_keys"] = node["group_by"]
            if node.get("aggregates"):
                kwargs["aggregation_functions"] = node["aggregates"]

        elif logical_type == LogicalOperatorType.SORT:
            if node.get("sort_keys"):
                sort_keys = []
                for key in node["sort_keys"].split(","):
                    key = key.strip()
                    ordering = re.search(r"\s+(ASC|DESC)(?:\s+NULLS\s+(?:FIRST|LAST))?$", key, flags=re.IGNORECASE)
                    direction = ordering.group(1).upper() if ordering else "ASC"
                    expr = key[: ordering.start()].strip() if ordering else key
                    sort_keys.append({"expr": expr, "direction": direction})
                kwargs["sort_keys"] = sort_keys

        elif logical_type == LogicalOperatorType.FILTER:
            if node.get("filter_expression"):
                kwargs["filter_expressions"] = [node["filter_expression"]]

        elif logical_type == LogicalOperatorType.PROJECT:
            if node.get("projection_exprs"):
                kwargs["projection_expressions"] = [node["projection_exprs"]]

        for key in ("limit_count", "offset_count"):
            if node.get(key) is not None:
                kwargs[key] = node[key]

        properties: dict[str, Any] = {}
        if node.get("metrics"):
            properties.update(node["metrics"])

        physical_op = self._create_physical_operator(
            operator_str,
            properties=properties,
            platform_metadata={
                "details": node.get("details"),
            },
        )

        return self._create_logical_operator(
            operator_type=logical_type,
            children=[],
            physical_operator=physical_op,
            properties=properties,
            **kwargs,
        )

    def _map_operator_type(self, operator_str: str) -> LogicalOperatorType:
        normalized = operator_str.lower().strip()

        if normalized in self.OPERATOR_MAP:
            return self.OPERATOR_MAP[normalized]

        for key, value in self.OPERATOR_MAP.items():
            if key in normalized:
                return value

        return self._harmonize_operator_type(operator_str)
