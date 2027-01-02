from __future__ import annotations

import hashlib
import json
import logging
import re
from collections import Counter
from collections.abc import Callable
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

_JOINED_ORDER_RE = re.compile(r"[ _](?:ASC|DESC)(?:[ _]NULLS[ _](?:FIRST|LAST))?$")
_RANKING_NAMES = ("topnranking", "topnrownumber", "rownumber")
_SYMBOL_TOKEN_RE = re.compile(r"'(?:[^']|'')*'|(?<![\w$.:@])([A-Za-z_$][\w$]*)(?![\w$]|\s*\(|\.|:(?!:))")
_GENERATED_SUFFIX_RE = re.compile(r"[_$]\d+$")
_COLUMN_HANDLE_RE = re.compile(r"\w*Handle\s*[\[{(]")
_HANDLE_NAME_RE = re.compile(r"[\[{(,]\s*(?:name|logicalName|columnName)=([^,}\])]+)")
_TYPED_COLUMN_RE = re.compile(r"(?:(?:tpch|tpcds|\d+):)?([^()':]+)(?::(?!:).*)?")
_WORD_RE = re.compile(r"[\w$]+")
_EXPANDED_LIMIT = 1000


class PrestoTrinoQueryPlanParser(QueryPlanParser):
    _OPERATOR_KEYWORDS: tuple[tuple[str, LogicalOperatorType], ...] = (
        ("tablescan", LogicalOperatorType.SCAN),
        ("scan", LogicalOperatorType.SCAN),
        ("indexsource", LogicalOperatorType.SCAN),
        ("values", LogicalOperatorType.SCAN),
        ("join", LogicalOperatorType.JOIN),
        ("aggregat", LogicalOperatorType.AGGREGATE),
        ("groupid", LogicalOperatorType.AGGREGATE),
        ("distinctlimit", LogicalOperatorType.LIMIT),
        ("window", LogicalOperatorType.WINDOW),
        ("topn", LogicalOperatorType.SORT),
        ("sort", LogicalOperatorType.SORT),
        ("orderby", LogicalOperatorType.SORT),
        ("limit", LogicalOperatorType.LIMIT),
        ("output", LogicalOperatorType.PROJECT),
        ("filterproject", LogicalOperatorType.FILTER),
        ("project", LogicalOperatorType.PROJECT),
        ("filter", LogicalOperatorType.FILTER),
        ("union", LogicalOperatorType.UNION),
        ("intersect", LogicalOperatorType.INTERSECT),
        ("except", LogicalOperatorType.EXCEPT),
    )

    def __init__(self, platform_name: str = "presto_trino"):
        super().__init__(platform_name)
        self._referenced_fragments: set[str] = set()
        self._expanded_fragments: set[str] = set()
        self._reset_symbols()

    def _reset_symbols(self) -> None:
        self._expressions: dict[str, str] = {}
        self._scan_columns: dict[str, str] = {}
        self._columns: set[str] = set()
        self._symbols: set[str] = set()
        self._scans: Counter[str] = Counter()
        self._outputs: list[tuple[LogicalOperator, list[tuple[str, str]]]] = []
        self._unnests: list[tuple[LogicalOperator, list[str]]] = []
        self._resolved: dict[str, str | None] = {}

    def _parse_impl(self, query_id: str, explain_output: str) -> QueryPlanDAG:
        if not explain_output or not explain_output.strip():
            raise ValueError("Empty EXPLAIN output")

        try:
            payload = json.loads(explain_output)
        except json.JSONDecodeError as exc:
            raise ValueError(f"EXPLAIN output is not valid JSON: {exc}") from exc

        self._referenced_fragments = set()
        self._expanded_fragments = set()
        self._reset_symbols()

        fragments = self._extract_fragments(payload)
        if fragments is not None:
            root_id = min(fragments, key=lambda fid: self._fragment_sort_key(fid))
            self._expanded_fragments.add(root_id)
            root = self._build_operator(fragments[root_id], fragments=fragments, visited={root_id})
        else:
            root_node = self._find_root_node(payload)
            if root_node is None:
                raise ValueError("No plan node found in EXPLAIN (FORMAT JSON) output")
            root = self._build_operator(root_node)

        missing = self._referenced_fragments - self._expanded_fragments
        if missing:
            ids = ", ".join(sorted(missing, key=self._fragment_sort_key))
            raise ValueError(f"EXPLAIN output references plan fragments that were never expanded: {ids}")

        self._canonicalize_symbols(root)

        return QueryPlanDAG(
            query_id=query_id,
            platform=self.platform_name,
            logical_root=root,
            raw_explain_output=explain_output,
        )

    @staticmethod
    def _fragment_sort_key(fragment_id: str) -> tuple[int, str]:
        text = str(fragment_id)
        return (int(text), "") if text.isdigit() else (1 << 30, text)

    def _extract_fragments(self, payload: Any) -> dict[str, dict[str, Any]] | None:
        if not isinstance(payload, dict) or "name" in payload:
            return None
        fragments = {str(key): value for key, value in payload.items() if isinstance(value, dict) and "name" in value}
        if fragments and len(fragments) == len(payload):
            return fragments
        return None

    def _find_root_node(self, payload: Any) -> dict[str, Any] | None:
        if isinstance(payload, list):
            payload = payload[0] if payload else None
        if not isinstance(payload, dict):
            return None
        if "name" in payload:
            return payload
        return None

    def _build_operator(
        self,
        node: dict[str, Any],
        fragments: dict[str, dict[str, Any]] | None = None,
        visited: set[str] | None = None,
    ) -> LogicalOperator:
        name = str(node.get("name", "")).strip()
        details = self._node_details(node)
        logical_type = self._map_operator_type(name)

        raw_children = node.get("children")
        children = [
            self._build_operator(child, fragments, visited)
            for child in (raw_children if isinstance(raw_children, list) else [])
            if isinstance(child, dict)
        ]

        is_remote = self._is_remote_source(name)
        source_ids = (
            self._source_fragment_ids(node)
            if is_remote or self._extract_descriptor_field(node, ("sourceFragmentIds",))
            else []
        )
        self._referenced_fragments.update(source_ids)
        if fragments and is_remote:
            children.extend(self._expand_remote_sources(source_ids, fragments, visited or set()))

        kwargs: dict[str, Any] = {}
        if logical_type == LogicalOperatorType.SCAN:
            table = self._extract_table(node, details)
            if table:
                kwargs["table_name"] = self._unqualified_table(table)
        output_columns = self._output_columns(node) if name.lower() == "output" else []
        if not output_columns:
            self._record_symbols(node, logical_type, kwargs.get("table_name"))
        if logical_type in (LogicalOperatorType.SCAN, LogicalOperatorType.FILTER):
            predicate = self._extract_descriptor_field(
                node, ("filterPredicate",)
            ) or self._extract_identifier_predicate(node)
            if predicate and predicate.strip():
                kwargs["filter_expressions"] = [predicate.strip()]
        elif logical_type == LogicalOperatorType.JOIN:
            kwargs = self._join_fields(node, name, details)
        elif logical_type == LogicalOperatorType.AGGREGATE:
            kwargs = self._aggregate_fields(node, name)
        elif logical_type == LogicalOperatorType.WINDOW:
            kwargs = self._window_fields(node)
        elif name.lower() == "sample":
            kwargs["filter_expressions"] = [f"Sample: {self._node_details(node)}"]
        columns = [] if output_columns else self._printed_columns(node, logical_type)
        if columns:
            kwargs["projection_expressions"] = columns

        if name.lower().startswith(_RANKING_NAMES):
            kwargs = self._ranking_fields(node)
        elif logical_type in (LogicalOperatorType.SORT, LogicalOperatorType.LIMIT) or name.lower() == "offset":
            kwargs.update(self._extract_ordering(node, name, logical_type))
        if flags := self._result_flags(node, name):
            kwargs["filter_expressions"] = [*kwargs.get("filter_expressions", []), *flags]

        physical_op = self._create_physical_operator(
            name or "Unknown",
            properties={},
            platform_metadata={
                "node_id": node.get("id"),
                "details": details or None,
            },
        )

        operator = self._create_logical_operator(
            operator_type=logical_type,
            children=children,
            physical_operator=physical_op,
            **kwargs,
        )
        if output_columns:
            self._outputs.append((operator, output_columns))
        if "unnest" in name.lower():
            self._record_unnest(node, operator)
        return operator

    def _join_fields(self, node: dict[str, Any], name: str, details: str) -> dict[str, Any]:
        fields: dict[str, Any] = {"join_type": self._classify_join_type(name)}
        conditions = [
            condition
            for condition in (
                self._extract_join_condition(node, details),
                self._extract_descriptor_field(node, ("filter",)),
            )
            if condition
        ]
        if conditions:
            fields["join_conditions"] = conditions
        return fields

    def _aggregate_fields(self, node: dict[str, Any], name: str) -> dict[str, Any]:
        fields: dict[str, Any] = {}
        if functions := self._extract_aggregate_functions(node):
            fields["aggregation_functions"] = functions
        keys = self._extract_descriptor_field(node, ("keys", "groupingKeys", "group_by", "symbols"))
        if not keys and name.lower() == "groupid":
            keys = node.get("identifier")
        if not keys:
            name_keys = re.search(r"\)\[([^\]]*)\]\s*$", name)
            keys = name_keys.group(1) if name_keys else None
        if keys:
            fields["group_by_keys"] = split_top_level(bracketed(keys))
        return fields

    def _record_symbols(self, node: dict[str, Any], logical_type: LogicalOperatorType, table: str | None) -> None:
        self._symbols.update(self._output_symbols(node))
        label = table or "?"
        if logical_type == LogicalOperatorType.SCAN:
            self._scans[label] += 1
            if self._scans[label] > 1:
                label = f"{label}#{self._scans[label]}"
        for line in self._detail_lines(node):
            symbol, separator, expression = (part.strip() for part in line.partition(":="))
            if not separator:
                continue
            self._symbols.add(symbol)
            column = self._scanned_column(symbol, expression) if logical_type == LogicalOperatorType.SCAN else None
            if column:
                self._columns.update(_WORD_RE.findall(expression))
                self._scan_columns[symbol] = f"{label}.{column}"
            else:
                self._expressions[symbol] = expression

    @staticmethod
    def _scanned_column(symbol: str, expression: str) -> str | None:
        if _COLUMN_HANDLE_RE.match(expression):
            named = _HANDLE_NAME_RE.search(expression)
            return named.group(1) if named else expression
        if ":" not in expression and expression != symbol:
            return None
        typed = _TYPED_COLUMN_RE.fullmatch(expression)
        return typed.group(1) if typed else None

    @staticmethod
    def _output_symbols(node: dict[str, Any]) -> list[str]:
        outputs = node.get("outputs")
        if not isinstance(outputs, list):
            return []
        return [str(output["name"]) for output in outputs if isinstance(output, dict) and "name" in output]

    def _output_columns(self, node: dict[str, Any]) -> list[tuple[str, str]]:
        printed = self._extract_descriptor_field(node, ("columnNames",)) or node.get("identifier")
        names = split_top_level(bracketed(printed)) if isinstance(printed, str) else []
        symbols = self._output_symbols(node)
        if len(symbols) != len(names):
            assigned: dict[str, list[str]] = {}
            for line in self._detail_lines(node):
                name, separator, symbol = (part.strip() for part in line.partition(":="))
                if separator:
                    assigned.setdefault(name, []).append(symbol)
            symbols = [assigned[name].pop(0) if assigned.get(name) else name for name in names]
        self._symbols.update(symbols)
        return list(zip(names, symbols, strict=True))

    def _resolve_symbol(self, symbol: str, alias: Callable[[str], str]) -> str:
        if symbol in self._scan_columns:
            return self._scan_columns[symbol]
        if symbol not in self._expressions:
            return alias(symbol)
        if symbol in self._resolved:
            return self._resolved[symbol] or alias(symbol)
        self._resolved[symbol] = None
        text = _SYMBOL_TOKEN_RE.sub(
            lambda match: self._resolve_symbol(match[1], alias) if match[1] else match[0],
            self._expressions[symbol],
        )
        if len(text) > _EXPANDED_LIMIT:
            text = f"<expr x{hashlib.sha256(text.encode()).hexdigest()[:32]}>"
        self._resolved[symbol] = text
        return text

    def _result_flags(self, node: dict[str, Any], name: str) -> list[str]:
        flags = []
        if self._extract_descriptor_field(node, ("withTies",)):
            flags.append("WithTies")
        if self._extract_descriptor_field(node, ("isDistinct",)) or name.lower().startswith("distinctlimit"):
            flags.append("Distinct")
        return flags

    def _record_unnest(self, node: dict[str, Any], operator: LogicalOperator) -> None:
        printed = self._extract_descriptor_field(node, ("unnest",))
        if not printed:
            identifier = re.search(r"\bunnest=(.*)\]$", str(node.get("identifier", "")))
            printed = identifier.group(1) if identifier else None
        if printed:
            inputs = [entry.partition(":")[0] for entry in split_top_level(bracketed(printed))]
            self._unnests.append((operator, inputs))
        else:
            operator.filter_expressions = [*(operator.filter_expressions or []), f"Unnest: {self._node_details(node)}"]

    def _canonicalize_symbols(self, root: LogicalOperator) -> None:
        generated = {symbol for symbol in self._symbols - self._columns if _GENERATED_SUFFIX_RE.search(symbol)}
        aliases: dict[str, str] = {}
        counts: Counter[str] = Counter()

        def alias(token: str) -> str:
            if token not in generated:
                return token
            if token not in aliases:
                base = _GENERATED_SUFFIX_RE.sub("", token)
                counts[base] += 1
                aliases[token] = f"{base}_#{counts[base]}"
            return aliases[token]

        def rename(text: str) -> str:
            return _SYMBOL_TOKEN_RE.sub(lambda match: alias(match[1]) if match[1] else match[0], text)

        for operator, columns in self._outputs:
            sources = [(name, self._resolve_symbol(symbol, alias)) for name, symbol in columns]
            operator.projection_expressions = [
                name if source == name else f"{name} := {source}" for name, source in sources
            ]
        pending = [root]
        while pending:
            operator = pending.pop()
            pending.extend(reversed(operator.children))
            if not any(operator is output for output, _ in self._outputs):
                if operator.projection_expressions:
                    operator.projection_expressions = [rename(text) for text in operator.projection_expressions]
            for field in ("filter_expressions", "join_conditions", "aggregation_functions", "group_by_keys"):
                if values := getattr(operator, field):
                    setattr(operator, field, [rename(text) for text in values])
            if operator.sort_keys:
                operator.sort_keys = [{**key, "expr": rename(key["expr"])} for key in operator.sort_keys]
        for operator, inputs in self._unnests:
            sources = ", ".join(self._resolve_symbol(symbol, alias) for symbol in inputs)
            operator.filter_expressions = [*(operator.filter_expressions or []), f"Unnest: {sources}"]

    def _extract_ordering(self, node: dict[str, Any], name: str, logical_type: LogicalOperatorType) -> dict[str, Any]:
        identifier = node.get("identifier")
        body = identifier.strip().removeprefix("[").removesuffix("]") if isinstance(identifier, str) else ""
        compact = re.match(r"(\d+)(?: by \((.*)\))?(?:\]\[[^\]]*)*$", body)
        count = self._extract_descriptor_field(node, ("count", "limit")) or (compact.group(1) if compact else None)
        order = self._extract_descriptor_field(node, ("orderBy",)) or (compact.group(2) if compact else None)
        if order is None and compact is None and logical_type == LogicalOperatorType.SORT:
            order = body

        fields: dict[str, Any] = {}
        if count and count.isdigit():
            fields["offset_count" if name.lower() == "offset" else "limit_count"] = int(count)
        if sort_keys := self._sort_keys(order):
            fields["sort_keys"] = sort_keys
        return fields

    @staticmethod
    def _sort_keys(order: str | None) -> list[dict[str, str]]:
        return [
            sort_key(_JOINED_ORDER_RE.sub(lambda match: match.group().replace("_", " "), entry))
            for entry in split_top_level(bracketed(order or ""))
        ]

    def _window_fields(self, node: dict[str, Any]) -> dict[str, Any]:
        fields = {
            "aggregation_functions": self._extract_aggregate_functions(node),
            "group_by_keys": split_top_level(bracketed(self._window_clause(node, "partitionBy", "partition by") or "")),
            "sort_keys": self._sort_keys(self._window_clause(node, "orderBy", "order by")),
        }
        return {key: value for key, value in fields.items() if value}

    def _ranking_fields(self, node: dict[str, Any]) -> dict[str, Any]:
        fields = self._window_fields(node)
        if functions := self._assigned_expressions(node):
            fields["aggregation_functions"] = functions
        printed = re.search(r"\blimit\s*=?\s*(\d+)", self._node_details(node))
        if printed:
            fields["limit_count"] = int(printed.group(1))
        return fields

    @classmethod
    def _window_clause(cls, node: dict[str, Any], field: str, label: str) -> str | None:
        if declared := cls._extract_descriptor_field(node, (field,)):
            return declared
        identifier = node.get("identifier")
        start = identifier.find(f"{label} (") if isinstance(identifier, str) else -1
        return bracket_content(identifier, start + len(label)) if start >= 0 else None

    @staticmethod
    def _is_remote_source(name: str) -> bool:
        normalized = name.lower().replace(" ", "")
        return "remotesource" in normalized or "remotemerge" in normalized

    def _expand_remote_sources(
        self,
        source_ids: list[str],
        fragments: dict[str, dict[str, Any]],
        visited: set[str],
    ) -> list[LogicalOperator]:
        spliced: list[LogicalOperator] = []
        for fid in source_ids:
            if fid in visited or fid not in fragments:
                continue
            self._expanded_fragments.add(fid)
            spliced.append(self._build_operator(fragments[fid], fragments, visited | {fid}))
        return spliced

    @classmethod
    def _source_fragment_ids(cls, node: dict[str, Any]) -> list[str]:
        raw = cls._extract_descriptor_field(node, ("sourceFragmentIds", "sourceFragments", "sourceFragmentId"))
        if raw is None:
            details = node.get("details")
            raw = " ".join(details) if isinstance(details, list) else str(details or "")
        return re.findall(r"\d+", raw)

    @staticmethod
    def _node_details(node: dict[str, Any]) -> str:
        parts: list[str] = []
        identifier = node.get("identifier")
        if isinstance(identifier, str) and identifier.strip():
            parts.append(identifier.strip())
        descriptor = node.get("descriptor")
        if isinstance(descriptor, dict):
            for key, value in descriptor.items():
                text = str(value).strip()
                if text and text not in ("[]", "{}"):
                    parts.append(f"{key}={text}")
        details = node.get("details")
        if isinstance(details, str) and details.strip():
            parts.append(details.strip())
        elif isinstance(details, list):
            parts.extend(str(item).strip() for item in details if str(item).strip())
        return " ".join(parts)

    @classmethod
    def _map_operator_type(cls, name: str) -> LogicalOperatorType:
        normalized = name.lower().replace(" ", "").replace("_", "")
        for keyword, logical_type in cls._OPERATOR_KEYWORDS:
            if keyword in normalized:
                return logical_type
        if "exchange" in normalized or "remotesource" in normalized:
            return LogicalOperatorType.OTHER
        return LogicalOperatorType.OTHER

    @staticmethod
    def _extract_descriptor_field(node: dict[str, Any], keys: tuple[str, ...]) -> str | None:
        descriptor = node.get("descriptor")
        if isinstance(descriptor, dict):
            for key in keys:
                value = descriptor.get(key)
                if value not in (None, "", "[]"):
                    return str(value)
        return None

    def _extract_table(self, node: dict[str, Any], details: str) -> str | None:
        table = self._extract_descriptor_field(node, ("table", "qualifiedName", "sourceName"))
        if table:
            return table.strip("[]")
        identifier = node.get("identifier")
        if isinstance(identifier, str):
            handle = re.search(r"schemaName=([\w.-]+),\s*tableName=([\w.-]+)", identifier)
            if handle:
                return f"{handle.group(1)}.{handle.group(2)}"
            match = re.search(r"table\s*=\s*([\w.:\"-]+)", identifier) or re.search(
                r"\[?([\w.-]+(?::[\w.-]+)+)\]?", identifier
            )
            if match:
                return match.group(1).strip('[]"')
        match = re.search(r"table\s*=\s*([\w.:\"-]+)", details)
        if match:
            return match.group(1).strip('[]"')
        return None

    @staticmethod
    def _extract_identifier_predicate(node: dict[str, Any]) -> str | None:
        identifier = node.get("identifier")
        if not isinstance(identifier, str):
            return None
        marker = identifier.rfind("filterPredicate = ")
        if marker < 0:
            return None
        predicate = identifier[marker + len("filterPredicate = ") :].rstrip()
        predicate = re.sub(r",\s*projectLocality = \w+\]?$", "", predicate)
        return predicate.removesuffix("]").strip() or None

    @staticmethod
    def _classify_join_type(name: str) -> JoinType:
        node_kind = re.split(r"[\[(]", name.lower().replace(" ", ""), maxsplit=1)[0]
        for keyword, join_type in (
            ("semi", JoinType.SEMI),
            ("anti", JoinType.ANTI),
            ("left", JoinType.LEFT),
            ("right", JoinType.RIGHT),
            ("full", JoinType.FULL),
            ("cross", JoinType.CROSS),
        ):
            if keyword in node_kind:
                return join_type
        return JoinType.INNER

    @staticmethod
    def _unqualified_table(table: str) -> str:
        without_scale = re.sub(r":sf[\d.]+$", "", table.strip())
        return re.split(r"[.:]", without_scale)[-1].strip('"')

    @staticmethod
    def _detail_lines(node: dict[str, Any]) -> list[str]:
        details = node.get("details")
        lines = details.splitlines() if isinstance(details, str) else details
        if not isinstance(lines, list):
            return []
        return [re.sub(r"\s*\(\d+:\d+\)\s*$", "", str(line)).strip() for line in lines]

    @classmethod
    def _assigned_expressions(cls, node: dict[str, Any]) -> list[str]:
        assigned = (line.split(":=", 1) for line in cls._detail_lines(node))
        return [parts[1].strip() for parts in assigned if len(parts) == 2]

    @classmethod
    def _extract_aggregate_functions(cls, node: dict[str, Any]) -> list[str]:
        return [expression for expression in cls._assigned_expressions(node) if "(" in expression]

    @classmethod
    def _printed_columns(cls, node: dict[str, Any], logical_type: LogicalOperatorType) -> list[str]:
        if logical_type not in (LogicalOperatorType.SCAN, LogicalOperatorType.FILTER, LogicalOperatorType.PROJECT):
            return []
        lines = [line for line in cls._detail_lines(node) if line]
        return lines if logical_type == LogicalOperatorType.SCAN else [line for line in lines if ":=" in line]

    def _extract_join_condition(self, node: dict[str, Any], details: str) -> str | None:
        criteria = self._extract_descriptor_field(node, ("criteria", "on", "condition"))
        if criteria:
            return criteria.strip("[] ")
        match = re.search(r"\b(?:criteria|on|condition)\b\s*[=:]\s*\[?([^\]]+)\]?", details, re.IGNORECASE)
        if match:
            return match.group(1).strip()
        identifier = node.get("identifier")
        if isinstance(identifier, str):
            criteria_list = re.match(r"\[(\(.*=.*\))\](?:\[|$)", identifier.strip())
            if criteria_list and " AND " in criteria_list.group(1):
                return criteria_list.group(1)
            eq = re.search(r"\(([^)]*=[^)]*)\)", identifier)
            if eq:
                return eq.group(1).strip()
        return None
