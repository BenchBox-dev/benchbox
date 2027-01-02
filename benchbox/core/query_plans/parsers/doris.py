from __future__ import annotations

import logging
import re
from collections import Counter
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


class DorisQueryPlanParser(QueryPlanParser):
    _OPERATOR_KEYWORDS: tuple[tuple[str, LogicalOperatorType], ...] = (
        ("physicalolapscan", LogicalOperatorType.SCAN),
        ("physicalfilescan", LogicalOperatorType.SCAN),
        ("physicalschemascan", LogicalOperatorType.SCAN),
        ("physicaljdbcscan", LogicalOperatorType.SCAN),
        ("physicalesscan", LogicalOperatorType.SCAN),
        ("physicalhivescan", LogicalOperatorType.SCAN),
        ("scan", LogicalOperatorType.SCAN),
        ("physicalhashjoin", LogicalOperatorType.JOIN),
        ("physicalnestedloopjoin", LogicalOperatorType.JOIN),
        ("join", LogicalOperatorType.JOIN),
        ("physicalhashaggregate", LogicalOperatorType.AGGREGATE),
        ("hashagg", LogicalOperatorType.AGGREGATE),
        ("aggregate", LogicalOperatorType.AGGREGATE),
        ("physicalquicksort", LogicalOperatorType.SORT),
        ("physicaltopn", LogicalOperatorType.SORT),
        ("sort", LogicalOperatorType.SORT),
        ("physicallimit", LogicalOperatorType.LIMIT),
        ("limit", LogicalOperatorType.LIMIT),
        ("physicalproject", LogicalOperatorType.PROJECT),
        ("project", LogicalOperatorType.PROJECT),
        ("physicalwindow", LogicalOperatorType.WINDOW),
        ("window", LogicalOperatorType.WINDOW),
        ("physicalunion", LogicalOperatorType.UNION),
        ("union", LogicalOperatorType.UNION),
        ("physicalexcept", LogicalOperatorType.EXCEPT),
        ("physicalintersect", LogicalOperatorType.INTERSECT),
        ("physicalfilter", LogicalOperatorType.FILTER),
        ("vselect", LogicalOperatorType.FILTER),
        ("vtop", LogicalOperatorType.SORT),
        ("vanalytic", LogicalOperatorType.WINDOW),
        ("vexcept", LogicalOperatorType.EXCEPT),
        ("vintersect", LogicalOperatorType.INTERSECT),
        ("filter", LogicalOperatorType.FILTER),
        ("physicalcte", LogicalOperatorType.CTE),
        ("physicaldistribute", LogicalOperatorType.OTHER),
        ("physicalresultsink", LogicalOperatorType.OTHER),
        ("sink", LogicalOperatorType.OTHER),
    )

    FIELDS_NOT_PRINTED: tuple[str, ...] = ("group_keys", "aggregates", "sort_keys", "limit")

    _LINE_RE = re.compile(r"^(?P<dashes>-*)(?P<content>.*)$")
    _FRAGMENT_RE = re.compile(r"^PLAN FRAGMENT (\d+)\s*$", re.MULTILINE)
    _FRAGMENT_NODE_RE = re.compile(r"^(?P<prefix>[ |\-]*?)(?P<id>\d+):(?P<label>[A-Za-z].*)$")
    _SINK_EXCHANGE_RE = re.compile(r"EXCHANGE ID:\s*(\d+)")
    _TABLE_RE = re.compile(r"TABLE:\s*([\w.$-]+)")
    _SELECTED_INDEX_RE = re.compile(r"TABLE:\s*(?:[\w$-]+\.)*([\w$-]+)\(([\w$-]+)\)")
    _VERBOSE_JOIN_RE = re.compile(r"join op:\s*([A-Z_ ]*?JOIN)")
    _RIGHT_SIDE_RE = re.compile(r"right[_ ]?(?:semi|anti|mark)", re.IGNORECASE)
    _NULL_AWARE_RE = re.compile(r"null[_ ]aware", re.IGNORECASE)
    _RESIDUAL_JOIN_LABELS = ("other join predicates:", "mark join predicates:", "other predicates:", "join conjuncts:")
    _LABEL_RE = re.compile(r"[A-Za-z][A-Za-z ]*:")
    _SLOT_RE = re.compile(r"""('[^'\n]*'|"[^"\n]*")|\[#(\d+)\]""")
    _SLOT_DESCRIPTOR_RE = re.compile(r"SlotDescriptor\{id=(\d+), col=([^,]*)")
    _RANKED_NAME_RE = re.compile(r"#\d+$")
    _REPEAT_RE = re.compile(r"(repeat: repeat \d+ lines )\[(\[.*\])\]")
    _ID_LIST_RE = re.compile(r"\[([\d, ]*)\]")

    def __init__(self):
        super().__init__("doris")

    def _parse_impl(self, query_id: str, explain_output: str) -> QueryPlanDAG:
        self._require_plan_text(explain_output)

        if self._FRAGMENT_RE.search(explain_output):
            root = self._parse_fragments(explain_output)
        else:
            parsed_nodes = self._parse_lines(explain_output)
            if not parsed_nodes:
                raise ValueError("No operators found in EXPLAIN SHAPE PLAN output")
            root = self._build_tree(parsed_nodes)
        if root is None:
            raise ValueError("Could not determine root operator")
        return QueryPlanDAG(
            query_id=query_id,
            platform=self.platform_name,
            logical_root=root,
            raw_explain_output=explain_output,
        )

    def _resolve_slot_ids(self, explain_output: str) -> str:
        body, _, descriptors = explain_output.partition("\nTuples:")
        columns = dict(self._SLOT_DESCRIPTOR_RE.findall(descriptors))
        totals = Counter(columns.values())
        seen: Counter[str] = Counter()
        suffixes: dict[str, str] = {}
        for slot, column in columns.items():
            seen[column] += 1
            if self._RANKED_NAME_RE.search(column):
                suffixes[slot] = f"[#{slot}]"
            else:
                suffixes[slot] = f"#{seen[column]}" if totals[column] > 1 else ""

        def resolve(slot: str) -> str:
            return suffixes.setdefault(slot, f"#{len(suffixes) + 1}")

        def grouping_set(match: re.Match[str]) -> str:
            slots = re.findall(r"\d+", match[1])
            return f"[{', '.join(sorted(columns.get(slot, '') + resolve(slot) for slot in slots))}]"

        body = self._SLOT_RE.sub(lambda match: match[1] or resolve(match[2]), body)
        return self._REPEAT_RE.sub(lambda match: f"{match[1]}[{self._ID_LIST_RE.sub(grouping_set, match[2])}]", body)

    def _parse_fragments(self, explain_output: str) -> LogicalOperator | None:
        pieces = self._FRAGMENT_RE.split(self._resolve_slot_ids(explain_output))
        roots: dict[int, LogicalOperator] = {}
        sink_exchange: dict[int, int] = {}
        exchanges: list[tuple[int, int, LogicalOperator]] = []
        for index in range(1, len(pieces) - 1, 2):
            fragment_id = int(pieces[index])
            root, exchange_nodes, sink_id = self._parse_fragment(pieces[index + 1])
            if root is None:
                continue
            roots[fragment_id] = root
            if sink_id is not None:
                sink_exchange[fragment_id] = sink_id
            for exchange_id, node in exchange_nodes:
                exchanges.append((exchange_id, fragment_id, node))
        for fragment_id, exchange_id in sink_exchange.items():
            target = next(
                (node for eid, owner, node in exchanges if eid == exchange_id and owner != fragment_id),
                None,
            )
            if target is not None:
                target.children.append(roots[fragment_id])
        return roots.get(min(roots)) if roots else None

    def _parse_fragment(
        self, text: str
    ) -> tuple[LogicalOperator | None, list[tuple[int, LogicalOperator]], int | None]:
        sink = self._SINK_EXCHANGE_RE.search(text)
        entries: list[dict[str, Any]] = []
        outputs: list[str] = []
        in_outputs = False
        for line in text.splitlines():
            if line.strip() == "OUTPUT EXPRS:":
                in_outputs = True
                continue
            if in_outputs and line.startswith("    ") and line.strip():
                outputs.append(line.strip())
                continue
            in_outputs = False
            match = self._FRAGMENT_NODE_RE.match(line)
            if match:
                entries.append(
                    {
                        "id": int(match.group("id")),
                        "label": match.group("label").strip(),
                        "col": len(match.group("prefix")),
                        "build": "----" in match.group("prefix"),
                        "lines": [],
                    }
                )
            elif entries:
                entries[-1]["lines"].append(line.strip().lstrip("|").strip())
        stack: list[tuple[int, LogicalOperator]] = []
        root: LogicalOperator | None = None
        exchange_nodes: list[tuple[int, LogicalOperator]] = []
        for entry in entries:
            operator = self._convert_fragment_node(entry["label"], entry["lines"])
            if "exchange" in entry["label"].lower().split("(")[0]:
                exchange_nodes.append((entry["id"], operator))
            while stack and (stack[-1][0] > entry["col"] or (entry["build"] and stack[-1][0] >= entry["col"])):
                stack.pop()
            if stack:
                stack[-1][1].children.append(operator)
            elif root is None:
                root = operator
                if outputs:
                    root.projection_expressions = self._output_expressions(root.projection_expressions or [], outputs)
            stack.append((entry["col"], operator))
        return root, exchange_nodes, int(sink.group(1)) if sink else None

    def _output_expressions(self, projections: list[str], outputs: list[str]) -> list[str]:
        if not projections:
            return outputs
        if len(projections) != len(outputs):
            return [*projections, *(f"output: {expr}" for expr in outputs)]
        return [
            expr if self._RANKED_NAME_RE.sub("", expr) == self._RANKED_NAME_RE.sub("", name) else f"{expr} AS {name}"
            for expr, name in zip(projections, outputs, strict=True)
        ]

    def _selected_index(self, lines: list[str]) -> dict[str, Any]:
        for line in lines:
            selected = self._SELECTED_INDEX_RE.match(line)
            if selected and selected.group(1) != selected.group(2):
                return {"index_name": selected.group(2)}
        return {}

    def _convert_fragment_node(self, label: str, lines: list[str]) -> LogicalOperator:
        name = re.match(r"[A-Za-z][\w -]*?(?=\s*\(|\s*$)", label)
        name_text = name.group(0).strip() if name else label.split("(")[0].strip()
        logical_type = self._map_operator_type(name_text)
        kwargs = self._fragment_fields(logical_type, lines)
        properties = self._selected_index(lines) if logical_type == LogicalOperatorType.SCAN else {}
        physical_op = self._create_physical_operator(
            name_text,
            properties=properties,
            platform_metadata={"details": " ".join(line for line in lines if line) or None},
        )
        return self._create_logical_operator(
            operator_type=logical_type,
            children=[],
            physical_operator=physical_op,
            **kwargs,
        )

    def _fragment_fields(self, logical_type: LogicalOperatorType, lines: list[str]) -> dict[str, Any]:
        kwargs: dict[str, Any] = {}
        projections: list[str] = []
        if logical_type == LogicalOperatorType.SCAN:
            kwargs = self._scan_fields(lines)
        elif logical_type == LogicalOperatorType.JOIN:
            kwargs, projections = self._join_fields(lines)
        elif logical_type == LogicalOperatorType.WINDOW:
            kwargs = self._window_fields(lines)
        elif logical_type == LogicalOperatorType.AGGREGATE:
            kwargs = self._aggregate_fields(lines)
        elif logical_type in (LogicalOperatorType.UNION, LogicalOperatorType.EXCEPT, LogicalOperatorType.INTERSECT):
            projections = self._set_operands(lines)
        for line in lines:
            if line.startswith("final projections:"):
                projections.extend(split_top_level(line.removeprefix("final projections:")))
            elif line.startswith("repeat: "):
                kwargs["group_by_keys"] = [line]
            elif logical_type in (LogicalOperatorType.SORT, LogicalOperatorType.WINDOW) and line.startswith(
                "order by:"
            ):
                kwargs["sort_keys"] = [sort_key(key) for key in split_top_level(line.removeprefix("order by:"))]
            elif bound := re.fullmatch(r"(limit|offset): (\d+)", line):
                key, count = bound.groups()
                if key == "limit" or int(count):
                    kwargs[f"{key}_count"] = int(count)
        if projections:
            kwargs["projection_expressions"] = projections
        return kwargs

    def _scan_fields(self, lines: list[str]) -> dict[str, Any]:
        kwargs: dict[str, Any] = {}
        for line in lines:
            table = self._TABLE_RE.match(line)
            if table:
                kwargs["table_name"] = table.group(1)
            elif line.startswith("PREDICATES:"):
                kwargs["filter_expressions"] = [line.removeprefix("PREDICATES:").strip()]
        return kwargs

    def _join_fields(self, lines: list[str]) -> tuple[dict[str, Any], list[str]]:
        kwargs: dict[str, Any] = {}
        side: list[str] = []
        for line in lines:
            join_op = self._VERBOSE_JOIN_RE.match(line)
            if join_op:
                kwargs["join_type"] = self._classify_join_type(join_op.group(1))
                if self._RIGHT_SIDE_RE.search(join_op.group(1)):
                    side.append("right side")
                if self._NULL_AWARE_RE.search(join_op.group(1)):
                    kwargs.setdefault("join_conditions", []).append("NullAware: true")
            elif line.startswith("equal join conjunct:"):
                kwargs.setdefault("join_conditions", []).append(line.removeprefix("equal join conjunct:").strip())
            elif line == "isMarkJoin: true" or line.startswith(self._RESIDUAL_JOIN_LABELS):
                kwargs.setdefault("join_conditions", []).append(line)
        return kwargs, side

    @staticmethod
    def _window_fields(lines: list[str]) -> dict[str, Any]:
        kwargs: dict[str, Any] = {}
        for line in lines:
            label, _, value = line.partition(": ")
            if label == "functions":
                kwargs.setdefault("aggregation_functions", []).extend(split_top_level(bracketed(value)))
            elif label == "window":
                kwargs.setdefault("aggregation_functions", []).append(line)
            elif label == "partition by":
                kwargs["group_by_keys"] = split_top_level(value)
        return kwargs

    @staticmethod
    def _aggregate_fields(lines: list[str]) -> dict[str, Any]:
        kwargs: dict[str, Any] = {}
        for line in lines:
            if line.startswith("group by:"):
                kwargs["group_by_keys"] = split_top_level(line.removeprefix("group by:"))
            elif line.startswith("output:"):
                kwargs["aggregation_functions"] = split_top_level(line.removeprefix("output:"))
        return kwargs

    def _set_operands(self, lines: list[str]) -> list[str]:
        operands: list[str] = []
        if "child exprs:" in lines:
            for line in lines[lines.index("child exprs:") + 1 :]:
                if not line or self._LABEL_RE.match(line):
                    break
                operands.append(line)
        return operands

    def _parse_lines(self, explain_output: str) -> list[dict[str, Any]]:
        parsed: list[dict[str, Any]] = []
        for raw_line in explain_output.splitlines():
            stripped = raw_line.strip()
            if not stripped:
                continue
            match = self._LINE_RE.match(stripped)
            content = match.group("content").strip()
            if not content or not content[0].isalpha():
                continue
            depth = len(match.group("dashes")) // 2
            parsed.append({"depth": depth, "content": content})
        return parsed

    def _build_tree(self, parsed_nodes: list[dict[str, Any]]) -> LogicalOperator | None:
        stack: list[tuple[int, LogicalOperator]] = []
        root: LogicalOperator | None = None

        for node in parsed_nodes:
            logical_op = self._convert_to_logical_operator(node["content"])
            while stack and stack[-1][0] >= node["depth"]:
                stack.pop()
            if not stack:
                if root is None:
                    root = logical_op
                else:
                    root.children.append(logical_op)
            else:
                stack[-1][1].children.append(logical_op)
            stack.append((node["depth"], logical_op))

        return root

    @staticmethod
    def _shape_join_conditions(content: str) -> list[str]:
        tail = content.partition("]")[2].strip()
        conditions = []
        if not tail.startswith("("):
            for label in ("hashCondition=", "otherCondition="):
                start = content.find(label)
                if start >= 0:
                    condition = bracket_content(content, start)
                    if condition:
                        conditions.append(condition)
            return conditions
        while tail.startswith("("):
            predicate = bracket_content(tail)
            if predicate is None:
                break
            if predicate.strip():
                conditions.append(predicate.strip())
            tail = tail[len(predicate) + 2 :].lstrip()
        return conditions

    def _convert_to_logical_operator(self, content: str) -> LogicalOperator:
        name_match = re.match(r"([A-Za-z][\w]*)", content)
        name = name_match.group(1) if name_match else content
        qualifier = self._extract_qualifier(content)
        logical_type = self._map_operator_type(name)

        kwargs: dict[str, Any] = {}
        if logical_type == LogicalOperatorType.SCAN and qualifier:
            kwargs["table_name"] = qualifier
        elif logical_type == LogicalOperatorType.FILTER:
            condition = bracket_content(content)
            if condition:
                kwargs["filter_expressions"] = [condition]
        elif logical_type == LogicalOperatorType.JOIN:
            if join_type := self._classify_join_type(qualifier):
                kwargs["join_type"] = join_type
            if qualifier and self._RIGHT_SIDE_RE.search(qualifier):
                kwargs["projection_expressions"] = ["right side"]
            conditions = self._shape_join_conditions(content)
            if qualifier and self._NULL_AWARE_RE.search(qualifier):
                conditions.append("NullAware: true")
            if conditions:
                kwargs["join_conditions"] = conditions

        physical_op = self._create_physical_operator(
            name,
            properties={},
            platform_metadata={"details": qualifier or None},
        )
        return self._create_logical_operator(
            operator_type=logical_type,
            children=[],
            physical_operator=physical_op,
            **kwargs,
        )

    @staticmethod
    def _extract_qualifier(content: str) -> str | None:
        match = re.search(r"\[([^\]]*)\]", content)
        return match.group(1).strip() if match else None

    @classmethod
    def _map_operator_type(cls, name: str) -> LogicalOperatorType:
        normalized = name.lower().replace(" ", "").replace("_", "")
        for keyword, logical_type in cls._OPERATOR_KEYWORDS:
            if keyword in normalized:
                return logical_type
        return LogicalOperatorType.OTHER

    def _classify_join_type(self, qualifier: str | None) -> JoinType | str | None:
        if not qualifier:
            return None
        lowered = qualifier.lower()
        for word in ("semi", "anti", "inner", "left", "right", "full", "cross"):
            if word in lowered:
                return JoinType(word)
        return lowered.split()[0]


__all__ = ["DorisQueryPlanParser"]
