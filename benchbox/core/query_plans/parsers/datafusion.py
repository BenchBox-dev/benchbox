from __future__ import annotations

import logging
import re
from typing import Any

from benchbox.core.query_plans.parsers.base import QueryPlanParser, strip_estimates
from benchbox.core.query_plans.parsers.text import (
    NULLS_EQUAL,
    bracket_content,
    path_tail,
    scan_predicate,
    sort_key,
    split_top_level,
)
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


_FILE_GROUPS_RE = re.compile(r"file_groups=\{[^\[]*\[\[([^\],]+?)(?::\d+\.\.\d+)?[\],]")
_PARTITION_DIRS_RE = re.compile(r"((?:[^/\[\],]+=[^/\[\],]*/)+)[^/\[\],]+(?=[\],])")
_SCANNED_NAME_RE = re.compile(r"TableScan: (.+?)(?= projection=| full_filters=| partial_filters=| fetch=|$)")
_TYPED_LITERAL_RE = re.compile(
    r'\b((?:Utf8View|LargeUtf8|Utf8|Date32|Date64|Timestamp\w*|Time\d\w*)\()"((?:[^"\\]|\\.)*)"(?=[,)])'
)

_PASSTHROUGH_OPERATORS = frozenset(
    {
        "coalescebatchesexec",
        "coalesceexec",
        "coalescepartitionsexec",
        "filterexec",
        "globallimitexec",
        "interleaveexec",
        "locallimitexec",
        "repartitionexec",
        "sortexec",
        "sortpreservingmergeexec",
        "unionexec",
    }
)


def _column_name(entry: str) -> str:
    return re.sub(r"@\d+$", "", entry.rpartition(" as ")[2])


def _joined_columns(details: str, inputs: list[list[str] | None]) -> list[str] | None:
    if len(inputs) != 2:
        return None
    declared = re.search(r"\bjoin_type=(\w+)", details)
    kind = declared.group(1).lower() if declared else ""
    left, right = inputs
    if kind.endswith(("semi", "anti", "mark")):
        side = right if kind.startswith("right") else left
        if side is None:
            return None
        return [*side, "mark"] if kind.endswith("mark") else side
    if left is None or right is None:
        return None
    return left + right


def _output_columns(operator: str, details: str, inputs: list[list[str] | None]) -> list[str] | None:
    if operator == "projectionexec":
        expressions = _bracketed(details, "expr")
        return None if expressions is None else [_column_name(e) for e in split_top_level(expressions)]
    projected = _bracketed(details, "projection")
    if projected is not None:
        return [_column_name(e) for e in split_top_level(projected)]
    if "join" in operator:
        return _joined_columns(details, inputs)
    if operator == "aggregateexec" and re.search(r"\bmode=(?:Final|Single)", details):
        grouped = split_top_level(_bracketed(details, "gby") or "")
        return [_column_name(e) for e in grouped + split_top_level(_bracketed(details, "aggr") or "")]
    if operator in _PASSTHROUGH_OPERATORS and inputs:
        return inputs[0]
    return None


def _label_join_columns(nodes: list[dict[str, Any]]) -> None:
    ancestors: list[dict[str, Any]] = []
    for node in nodes:
        node["inputs"] = []
        while ancestors and ancestors[-1]["indent"] >= node["indent"]:
            ancestors.pop()
        if ancestors:
            ancestors[-1]["inputs"].append(node)
        ancestors.append(node)

    for node in reversed(nodes):
        operator = node["operator"].lower()
        details = strip_estimates(node["details"])
        inputs = [child["columns"] for child in node["inputs"]]
        node["columns"] = _output_columns(operator, details, inputs)
        projected = _bracketed(details, "projection") if "join" in operator else None
        if projected is None:
            continue
        available = _joined_columns(details, inputs) or []
        labels = []
        for entry in split_top_level(projected):
            name, _, position = entry.rpartition("@")
            index = int(position) if name and position.isdigit() else len(available)
            if index < len(available) and available[index] == name:
                occurrence = available[:index].count(name)
                entry = f"{name}#{occurrence + 1}" if occurrence else name
            labels.append(entry)
        node.setdefault("projection_expressions", []).extend(labels)


def _logical_only_details(logical_lines: list[str]) -> list[str]:
    found = []
    scan = -1
    for line in logical_lines:
        stripped = line.strip()
        if stripped.startswith("Values:"):
            found.append(stripped)
        elif stripped.startswith("TableScan:"):
            scan += 1
            if filters := _bracketed(stripped, "full_filters"):
                found.extend(f"full_filters[{scan}]: {expression}" for expression in split_top_level(filters))
    return found


def _clean_lines(lines: list[str], table_paths: list[str]) -> list[str]:
    cleaned = []
    for line in lines:
        for path in table_paths:
            line = line.replace(f"{path}.", f"{path_tail(path.rstrip('/'))}.").replace(
                path, path_tail(path.rstrip("/"))
            )
        cleaned.append(_TYPED_LITERAL_RE.sub(lambda m: f"{m[1]}'{m[2].replace(chr(39), chr(39) * 2)}'", line))
    return cleaned


def _table_paths(logical_lines: list[str]) -> list[str]:
    found: set[str] = {match.group(1) for line in logical_lines if (match := _SCANNED_NAME_RE.search(line))}
    return sorted((name for name in found if "/" in name or "\\" in name), key=len, reverse=True)


class DataFusionQueryPlanParser(QueryPlanParser):
    FIELDS_NOT_PRINTED: tuple[str, ...] = ()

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

        if plan_lines[0].lstrip().startswith(("Error:", "DataFusion error:", "Failed to get query plan")):
            raise ValueError("DataFusion returned a planning error")

        table_paths = _table_paths(logical_lines)
        parsed_nodes = self._parse_lines(_clean_lines(plan_lines, table_paths))

        if not parsed_nodes:
            raise ValueError("No operators found in EXPLAIN output")

        self._name_file_scans(parsed_nodes, logical_lines)
        _label_join_columns(parsed_nodes)
        root = self._tree_from_last_root(parsed_nodes, "indent", self._convert_to_logical_operator)
        if physical_lines and (unprinted := _logical_only_details(_clean_lines(logical_lines, table_paths))):
            root.filter_expressions = (root.filter_expressions or []) + unprinted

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
        if columns := _bracketed(details, "projection"):
            node["projection_expressions"] = split_top_level(columns)
        if predicate := scan_predicate(details):
            node["scan_filter"] = predicate
        if filters := _bracketed(details, "full_filters"):
            node["full_filters"] = [f"full_filters: {expression}" for expression in split_top_level(filters)]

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
            while directories and "=" in directories[-1]:
                directories.pop()
            if not logical_lines:
                node["partitions"] = sorted(
                    {
                        "partition: " + re.sub(r"=([^/]*)", lambda m: f"='{m[1]}'", path.rstrip("/"))
                        for path in _PARTITION_DIRS_RE.findall(node["details"])
                    }
                )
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
        if re.search(r"\bjoin_type=Right(?:Semi|Anti|Mark)\b", details) or re.match(
            r"right(?:semi|anti|mark)\b", operator
        ):
            node["projection_expressions"] = ["right side"]
        keys = _bracketed(details, "on")
        if keys:
            conditions.append(keys)
        residual = re.search(r"\bfilter=(.+?)(?=,\s*(?:projection=|NullsEqual:)|$)", details, re.IGNORECASE)
        if residual:
            conditions.append(residual.group(1).strip())
        if NULLS_EQUAL in details:
            conditions.append(NULLS_EQUAL)
        if operator.endswith(" join") and details and "join_type=" not in details:
            conditions.append(details.strip())
        if conditions:
            node["join_conditions"] = conditions

    @staticmethod
    def _extract_sort_info(node: dict[str, Any], details: str) -> None:
        keys = _bracketed(details, "expr") or (bracket_content(details) if details.lstrip().startswith("[") else None)
        if keys:
            node["sort_keys"] = keys
        elif node["operator"].lower() == "sort" and details:
            node["sort_keys"] = re.sub(r",\s*fetch=\d+$", "", details)

    @staticmethod
    def _extract_projection_info(node: dict[str, Any], details: str) -> None:
        if expressions := _bracketed(details, "expr"):
            node["projection_exprs"] = expressions

    @staticmethod
    def _extract_aggregate_info(node: dict[str, Any], details: str) -> None:
        group_by = _bracketed(details, "gby") or _bracketed(details, "groupBy")
        if group_by:
            node["group_by"] = split_top_level(group_by)
        aggregates = _bracketed(details, "aggr")
        if aggregates:
            node["aggregates"] = split_top_level(aggregates)

    @staticmethod
    def _extract_limit_info(node: dict[str, Any], details: str) -> None:
        fetch_match = re.search(r"\b(?:fetch|limit)=(\d+)", details)
        if fetch_match:
            node["limit_count"] = int(fetch_match.group(1))
        skip_match = re.search(r"\bskip=(\d+)", details)
        if skip_match and int(skip_match.group(1)):
            node["offset_count"] = int(skip_match.group(1))

    @staticmethod
    def _scan_filters(node: dict[str, Any]) -> list[str]:
        filters = [node["scan_filter"]] if node.get("scan_filter") else []
        filters += node.get("partitions", []) + node.get("full_filters", [])
        if generators := _bracketed(node["details"], "batch_generators"):
            filters.append(re.sub(r",\s*batch_size=\d+", "", generators))
        return filters

    @staticmethod
    def _step_arguments(node: dict[str, Any]) -> dict[str, list[str]]:
        operator = node["operator"].lower()
        if operator == "values":
            return {"filter_expressions": [f"Values: {node['details']}"]}
        if operator.startswith("recursivequery"):
            if distinct := re.search(r"\bis_distinct=\w+", node["details"]):
                return {"projection_expressions": [distinct.group(0)]}
        return {}

    def _convert_to_logical_operator(self, node: dict[str, Any]) -> LogicalOperator:
        operator_str = node["operator"]
        logical_type = self._map_operator_type(operator_str)

        kwargs: dict[str, Any] = {}

        if logical_type == LogicalOperatorType.SCAN:
            if node.get("table"):
                kwargs["table_name"] = node["table"]
            if filters := self._scan_filters(node):
                kwargs["filter_expressions"] = filters

        elif logical_type == LogicalOperatorType.JOIN:
            kwargs["join_type"] = node.get("join_type", JoinType.INNER)

        elif logical_type == LogicalOperatorType.AGGREGATE:
            if node.get("group_by"):
                kwargs["group_by_keys"] = node["group_by"]
            if node.get("aggregates"):
                kwargs["aggregation_functions"] = node["aggregates"]

        elif logical_type == LogicalOperatorType.SORT:
            if node.get("sort_keys"):
                kwargs["sort_keys"] = [sort_key(key) for key in split_top_level(node["sort_keys"])]

        elif logical_type == LogicalOperatorType.FILTER:
            if node.get("filter_expression"):
                kwargs["filter_expressions"] = [node["filter_expression"]]

        elif logical_type == LogicalOperatorType.PROJECT:
            if node.get("projection_exprs"):
                kwargs["projection_expressions"] = [node["projection_exprs"]]

        kwargs.update(self._step_arguments(node))

        for key in ("join_conditions", "projection_expressions", "limit_count", "offset_count"):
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
