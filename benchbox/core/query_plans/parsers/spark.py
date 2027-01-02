from __future__ import annotations

import logging
import re
from typing import Any

from benchbox.core.query_plans.parsers.base import QueryPlanParser
from benchbox.core.query_plans.parsers.text import NULLS_EQUAL, scan_predicate, sort_key, split_top_level
from benchbox.core.results.query_plan_models import (
    JoinType,
    LogicalOperator,
    LogicalOperatorType,
    QueryPlanDAG,
)

logger = logging.getLogger(__name__)


_JOIN_TYPES = {
    "inner": JoinType.INNER,
    "cross": JoinType.CROSS,
    "left": JoinType.LEFT,
    "leftouter": JoinType.LEFT,
    "right": JoinType.RIGHT,
    "rightouter": JoinType.RIGHT,
    "full": JoinType.FULL,
    "fullouter": JoinType.FULL,
    "leftsemi": JoinType.SEMI,
    "rightsemi": JoinType.SEMI,
    "leftanti": JoinType.ANTI,
    "rightanti": JoinType.ANTI,
    "leftmark": JoinType.MARK,
}


def _items(text: str) -> list[str]:
    return split_top_level(text, quotes="")


def _list_after(text: str, marker: str) -> list[str]:
    start = text.find(marker + "[")
    if start == -1:
        return []
    start += len(marker) + 1
    depth = 1
    for end in range(start, len(text)):
        if text[end] == "[":
            depth += 1
        elif text[end] == "]":
            depth -= 1
            if not depth:
                return _items(text[start:end])
    return _items(text[start:])


def _without_self_alias(item: str) -> str:
    name = item[: (len(item) - len(" as ")) // 2]
    return name if item == f"{name} as {name}" else item


class SparkQueryPlanParser(QueryPlanParser):
    _OPERATOR_KEYWORDS: tuple[tuple[str, LogicalOperatorType], ...] = (
        ("filescan", LogicalOperatorType.SCAN),
        ("inmemorytablescan", LogicalOperatorType.SCAN),
        ("hivetablescan", LogicalOperatorType.SCAN),
        ("batchscan", LogicalOperatorType.SCAN),
        ("rowdatasourcescan", LogicalOperatorType.SCAN),
        ("datasourcescan", LogicalOperatorType.SCAN),
        ("datasourceexec", LogicalOperatorType.SCAN),
        ("datasourcev2scan", LogicalOperatorType.SCAN),
        ("scan", LogicalOperatorType.SCAN),
        ("broadcasthashjoin", LogicalOperatorType.JOIN),
        ("sortmergejoin", LogicalOperatorType.JOIN),
        ("shuffledhashjoin", LogicalOperatorType.JOIN),
        ("broadcastnestedloopjoin", LogicalOperatorType.JOIN),
        ("cartesianproduct", LogicalOperatorType.JOIN),
        ("join", LogicalOperatorType.JOIN),
        ("photongroupingagg", LogicalOperatorType.AGGREGATE),
        ("photonagg", LogicalOperatorType.AGGREGATE),
        ("hashaggregate", LogicalOperatorType.AGGREGATE),
        ("objecthashaggregate", LogicalOperatorType.AGGREGATE),
        ("sortaggregate", LogicalOperatorType.AGGREGATE),
        ("aggregate", LogicalOperatorType.AGGREGATE),
        ("photontopk", LogicalOperatorType.SORT),
        ("takeorderedandproject", LogicalOperatorType.SORT),
        ("sort", LogicalOperatorType.SORT),
        ("globallimit", LogicalOperatorType.LIMIT),
        ("locallimit", LogicalOperatorType.LIMIT),
        ("collectlimit", LogicalOperatorType.LIMIT),
        ("window", LogicalOperatorType.WINDOW),
        ("union", LogicalOperatorType.UNION),
        ("filter", LogicalOperatorType.FILTER),
        ("project", LogicalOperatorType.PROJECT),
        ("broadcastexchange", LogicalOperatorType.OTHER),
        ("shuffleexchange", LogicalOperatorType.OTHER),
        ("exchange", LogicalOperatorType.OTHER),
    )

    _PHYSICAL_HEADER = "== Physical Plan =="
    _TRUNCATED_FIELDS_RE = re.compile(r"(?:\[|\(|,|\bINSET)\s*\.\.\. \d+ more fields?\b")
    _PREFIX_RE = re.compile(r"^((?:\+- |:- |:  |   )*)(.*)$")
    _CODEGEN_RE = re.compile(r"^[*^](?:\(\d+\))?\s*")
    _TREE_MARKER_RE = re.compile(r"^(?:[+:]- |:  )", re.MULTILINE)
    _PART_FILE_RE = re.compile(r"^(?:part|chunk|data|file|\d+)(?:[-_.].*)?$|^[0-9a-f]{8}-[0-9a-f]{4}-", re.IGNORECASE)
    _FILE_GROUPS_RE = re.compile(r"file_groups=\{[^\[]*\[\[([^\],]+)")
    _FILE_SCAN_RE = re.compile(r"^FileScan \w+ \[")
    _SCAN_COLUMNS_RE = re.compile(r"^\w*Scan(?:Exec)?(?:Transformer)?\b(?:(?!\b\w+: )[^\[])*(?=\[)")
    _LOCATION_RE = re.compile(r"Location: \w+(?: ?\([^)]*\))?\[([^\],]+)\]")
    _UUID_SUFFIX_RE = re.compile(r"-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
    _METADATA_FILTERS_RE = re.compile(
        r"(?:DataFilters|PushedFilters|PartitionFilters): \[(.*?)(?:\]|(?<=\.\.\.))(?=, \w+: |$)"
    )
    _ATTRIBUTE_LIST_RE = re.compile(
        r"(?:\w*Scan(?:Exec)?(?:Transformer)?\b[^\[\n]*\[|output=\[|keys=\[|Project \[)([^\]]*)\]"
    )
    _ALIAS_REFERENCE_RE = re.compile(r"""'[^']*'|"[^"]*"|(?<![A-Za-z0-9_])#(\d+)""")

    _ID_RE = re.compile(r"(?:\b(?P<name>\w+))?#(?P<number>\d+)L?")
    _TRAILING_ID_RE = re.compile(r"#(\d+)L?$")
    _COLUMN_LIST_RE = re.compile(r"(?:output=|keys=|Project )(?=\[)")
    _CHOSEN_SEED_RE = re.compile(r"'(?:rand|randn|random|uuid)\((-?\d+)L?\)|'shuffle\([^\n]*?, (-?\d+)L?\)")
    _SEED_RE = re.compile(r"\b(?P<function>rand|randn|random)\((?P<seed>-?\d+)\)|\bSome\((?P<wrapped>-?\d{9,})\)")
    _CLOCK_RE = re.compile(r"\b(?:current_timestamp|current_date|current_time|localtimestamp|now)\(")
    _TIME_LITERAL_RE = re.compile(r"\b\d{4}-\d\d-\d\d(?: \d\d:\d\d:\d\d(?:\.\d+)?)?|\b\d\d:\d\d:\d\d(?:\.\d+)?")
    _EPOCH_LITERAL_RE = re.compile(r"(?<![\w.#])\d{10}(?![\w.])")
    _CONDITION_RE = re.compile(r"(?m)^[ :+\-]*(?:Filter|Join \w+(?:\([^)]*\))?,) (.+)$")
    _STEP_RE = re.compile(r"^(?:Photon)?(Expand|Sample|Generate|Range)(?:Exec(?:Transformer)?)?$")
    _SEEDED_SAMPLE_RE = re.compile(r"(?m)\bSample [^\n]*, (?:Bernoulli|System)\s*$")
    _DEFINITION_LIST_RE = re.compile(r"(?m)^[ :+\-]*(?:Aggregate|Project) (?:\[.*\], )?\[(.*)\]$")

    def __init__(self):
        super().__init__("spark")

    def _parse_impl(self, query_id: str, explain_output: str) -> QueryPlanDAG:
        self._require_plan_text(explain_output)

        physical_text = self._extract_physical_section(explain_output)
        if physical_text.lstrip().startswith(("Error occurred during query planning", "org.apache.spark.sql.")):
            raise ValueError("Spark returned a planning error")
        parsed_nodes = self._parse_lines(physical_text)
        if not parsed_nodes:
            raise ValueError("No operators found in Spark physical plan")

        self._prepare_references(parsed_nodes, physical_text, explain_output)
        self._filters_truncated = False
        root = self._tree_under_first_root(parsed_nodes, "depth", self._convert_to_logical_operator)
        if self._filters_truncated:
            root.properties["spark_filters_truncated"] = True
        if not self._flavor_is_datafusion and self._clock_conditions:
            root.filter_expressions = (root.filter_expressions or []) + self._clock_conditions
        if "more field" in physical_text and self._TRUNCATED_FIELDS_RE.search(physical_text):
            root.properties["spark_fields_truncated"] = True
        self._name_file_scans(root, self._logical_table_names(explain_output))
        return QueryPlanDAG(
            query_id=query_id,
            platform=self.platform_name,
            logical_root=root,
            raw_explain_output=explain_output,
        )

    def _extract_physical_section(self, explain_output: str) -> str:
        idx = explain_output.rfind(self._PHYSICAL_HEADER)
        physical = explain_output if idx == -1 else explain_output[idx + len(self._PHYSICAL_HEADER) :]
        return physical.partition("\n== Photon Explanation ==")[0]

    def _parse_lines(self, physical_text: str) -> list[dict[str, Any]]:
        parsed: list[dict[str, Any]] = []
        indented = not self._TREE_MARKER_RE.search(physical_text)
        for raw_line in physical_text.splitlines():
            if not raw_line.strip():
                continue
            if re.match(r"^\(\d+\) ", raw_line):
                break
            prefix, rest = self._PREFIX_RE.match(raw_line).groups()
            rest = rest.strip()
            if rest.startswith("==") and rest.endswith("=="):
                continue
            depth = (len(raw_line) - len(raw_line.lstrip())) // 2 if indented else len(prefix) // 3
            node_text = self._CODEGEN_RE.sub("", rest).strip()
            name_match = re.match(r"([A-Za-z][\w]*)", node_text)
            if not name_match:
                continue
            parsed.append({"depth": depth, "name": name_match.group(1), "details": node_text})
        return parsed

    def _prepare_spark_references(
        self, parsed_nodes: list[dict[str, Any]], physical_text: str, explain_output: str
    ) -> None:
        self._relation_names = self._view_names(explain_output)
        parsed_plan, analyzed_plan, optimized_plan = self._logical_sections(explain_output)
        self._definitions = self._output_definitions(optimized_plan)
        self._chosen_seeds = {first or second for first, second in self._CHOSEN_SEED_RE.findall(parsed_plan)}
        self._clock_plan = analyzed_plan if self._CLOCK_RE.search(analyzed_plan) else ""
        self._clock_definitions = {
            number: item
            for number, item in self._output_definitions(self._clock_plan).items()
            if self._CLOCK_RE.search(item)
        }
        self._definitions.update(self._clock_definitions)
        self._sample_seed_is_chosen = bool(self._SEEDED_SAMPLE_RE.search(explain_output))
        for names in self._ATTRIBUTE_LIST_RE.findall(physical_text):
            self._attribute_names.update(re.findall(r"(\w+)#\d+", names))
        for node in parsed_nodes:
            if self._STEP_RE.match(node["name"]):
                self._attribute_names.update(re.findall(r"(\w+)#\d+", node["details"]))
        for text in (physical_text, *self._definitions.values()):
            self._attribute_names.update(re.findall(r"(?: AS |lambda )(\w+)#\d+", text))
        self._attribute_names.update(("subquery", "dynamicpruning", "exists", "ScalarSubquery"))
        self._symbol_names: dict[str, str] = {}
        lists = [
            _list_after(physical_text[match.start() :], match.group(0))
            for match in self._COLUMN_LIST_RE.finditer(physical_text)
        ]
        for item in (*(item for listed in lists for item in listed), *self._definitions.values()):
            if trailing := self._TRAILING_ID_RE.search(item):
                name = item[: trailing.start()].rsplit(" AS ", 1)[-1]
                if word := re.search(r"\w+$", name):
                    self._attribute_names.add(word.group(0))
                elif not name.endswith((")", "]")):
                    self._symbol_names[trailing.group(1)] = name
        self._column_ids: dict[str, dict[str, int]] = {}
        for match in self._ID_RE.finditer(re.sub(r"\b(?:id=#|plan_id=)\d+", "", physical_text)):
            if self._is_column_id(match):
                ids = self._column_ids.setdefault(self._column_key(match), {})
                ids.setdefault(match["number"], len(ids) + 1)
        self._clock_conditions = [
            re.sub(r"#\d+L?", "", condition)
            for condition in self._CONDITION_RE.findall(self._clock_plan)
            if self._CLOCK_RE.search(condition)
        ]

    def _prepare_references(self, parsed_nodes: list[dict[str, Any]], physical_text: str, explain_output: str) -> None:
        self._aliases: dict[str, str] = {}
        self._attribute_names: set[str] = set()
        self._flavor_is_datafusion = any(
            node["name"].endswith("Exec") and node["details"].startswith(node["name"] + ":") for node in parsed_nodes
        )
        if not self._flavor_is_datafusion:
            self._prepare_spark_references(parsed_nodes, physical_text, explain_output)
            return
        for node in parsed_nodes:
            for value in self._fields(node["details"]).values():
                for item in _items(value.strip().removeprefix("[").removesuffix("]")):
                    alias = re.match(r"(.*) as #(\d+)$", re.sub(r"@\d+", "", item))
                    if alias and alias.group(1) != f"#{alias.group(2)}":
                        self._aliases.setdefault(alias.group(2), alias.group(1))
        logical = explain_output.partition(self._PHYSICAL_HEADER)[0]
        for projection in re.findall(r"(?m)^\s*Projection: (.*)$", logical):
            for item in _items(projection):
                if column := re.fullmatch(r"\w+\.(\w+) AS #(\d+)", item):
                    self._aliases.setdefault(column.group(2), column.group(1))
        referenced = set(re.findall(r"#(\d+)", physical_text))
        columns: dict[str, list[str]] = {}
        for number, name in self._aliases.items():
            if number in referenced and name.isidentifier():
                columns.setdefault(name, []).append(number)
        for name, numbers in columns.items():
            if len(numbers) > 1:
                self._aliases.update({number: f"{name}#{index}" for index, number in enumerate(numbers, 1)})

    @staticmethod
    def _view_names(explain_output: str) -> dict[str, str]:
        section = explain_output.split("== Analyzed Logical Plan ==", 1)[-1].split("== Optimized Logical Plan ==", 1)[0]
        aliases: list[tuple[int, str]] = []
        names: dict[str, str] = {}
        for line in section.splitlines():
            if alias := re.search(r"SubqueryAlias (\S+)", line):
                aliases.append((alias.start(), alias.group(1)))
            elif relation := re.search(r"Relation [^\[]*\[([^\]]*)\]", line):
                name = next((name for start, name in reversed(aliases) if start < relation.start()), None)
                if name:
                    names.update(dict.fromkeys(re.findall(r"#(\d+)", relation.group(1)), name))
        return names

    def _view_name(self, details: str) -> str | None:
        columns = re.match(r"FileScan \w+ \[([^\]]*)\]", details)
        if not columns or self._flavor_is_datafusion:
            return None
        ids = re.findall(r"#(\d+)", columns.group(1))
        return next((self._relation_names[i] for i in ids if i in self._relation_names), None)

    def _logical_sections(self, explain_output: str) -> tuple[str, str, str]:
        logical = explain_output.partition(self._PHYSICAL_HEADER)[0]
        before_optimized, _, optimized = logical.partition("== Optimized Logical Plan ==")
        parsed, _, analyzed = before_optimized.partition("== Analyzed Logical Plan ==")
        return parsed, analyzed, optimized

    def _output_definitions(self, logical: str) -> dict[str, str]:
        definitions: dict[str, str] = {}
        for listed in self._DEFINITION_LIST_RE.findall(logical):
            for item in _items(listed):
                number = self._TRAILING_ID_RE.search(item)
                if number and " AS " in item:
                    definitions[number.group(1)] = item
        return definitions

    def _output_column(self, item: str) -> str:
        number = self._TRAILING_ID_RE.search(item)
        definition = self._definitions.get(number.group(1)) if number else None
        if not definition or not definition.endswith(f" AS {item}"):
            return self._clean(item)
        name = self._clean(item)
        expression = self._clean(definition[: -len(f" AS {item}")])
        return name if expression == name else f"{expression} AS {name}"

    def _is_column_id(self, match: re.Match[str]) -> bool:
        if match["number"] in self._symbol_names:
            return True
        if match["name"]:
            return match["name"] in self._attribute_names
        return match.start() > 0 and match.string[match.start() - 1] in ")]"

    def _column_key(self, match: re.Match[str]) -> str:
        if symbol := self._symbol_names.get(match["number"]):
            return symbol
        if match["name"]:
            return match["name"]
        text = match.string
        depth = 0
        start = match.start()
        while start:
            start -= 1
            depth += (text[start] in ")]") - (text[start] in "([")
            if not depth:
                break
        while start and (text[start - 1].isalnum() or text[start - 1] in "_."):
            start -= 1
        return re.sub(r"#\d+L?", "", text[start : match.start()])

    def _numbered(self, match: re.Match[str]) -> str:
        if not self._is_column_id(match):
            return match.group(0)
        ids = self._column_ids.get(self._column_key(match), {})
        suffix = f"#{ids[match['number']]}" if len(ids) > 1 and match["number"] in ids else ""
        return (match["name"] or "") + suffix

    def _unseeded(self, match: re.Match[str]) -> str:
        if (match["seed"] or match["wrapped"]) in self._chosen_seeds:
            return match.group(0)
        return f"{match['function']}()" if match["function"] else "Some()"

    def _without_clock(self, match: re.Match[str]) -> str:
        literal = match.group(0)
        if literal.removesuffix(" 00:00:00") in self._clock_plan:
            return literal
        return "<now>"

    def _clean(self, text: str) -> str:
        if self._flavor_is_datafusion:
            return self._resolve(re.sub(r"@\d+", "", text), frozenset())
        text = self._ID_RE.sub(self._numbered, re.sub(r"\b(?:id=#|plan_id=)\d+", "", text))
        text = self._SEED_RE.sub(self._unseeded, text)
        if self._clock_plan:
            text = self._TIME_LITERAL_RE.sub(self._without_clock, text)
            if "unix_timestamp(" in self._clock_plan:
                text = self._EPOCH_LITERAL_RE.sub(self._without_clock, text)
        return text

    def _restore_clock_expressions(self, details: str, kwargs: dict[str, Any]) -> None:
        for index, item in enumerate(_list_after(details, "Project ")):
            trailing = self._TRAILING_ID_RE.search(item)
            if trailing and " AS " in item and trailing.group(1) in self._clock_definitions:
                kwargs["projection_expressions"][index] = self._output_column(item.rsplit(" AS ", 1)[-1])

    def _step_arguments(self, step: str, details: str) -> str:
        arguments = self._clean(details).partition(" ")[2]
        if step == "Range":
            return re.sub(r", splits=[^,)]+", "", arguments)
        if step == "Sample" and not self._sample_seed_is_chosen:
            return ", ".join(_items(arguments)[:3])
        return arguments

    def _resolve(self, text: str, seen: frozenset[str]) -> str:
        def replace(match: re.Match[str]) -> str:
            key = match.group(1)
            if key is None or key not in self._aliases or key in seen:
                return match.group(0)
            return self._resolve(self._aliases[key], seen | {key})

        return self._ALIAS_REFERENCE_RE.sub(replace, text)

    @staticmethod
    def _fields(details: str) -> dict[str, str]:
        _, separator, rest = details.partition(": ")
        if not separator:
            return {}
        fields: dict[str, str] = {}
        for part in _items(rest):
            key, equals, value = part.partition("=")
            if equals and key.isidentifier():
                fields.setdefault(key, value)
        return fields

    def _convert_to_logical_operator(self, node: dict[str, Any]) -> LogicalOperator:
        name = node["name"]
        details = node["details"]
        logical_type = self._map_operator_type(name)

        kwargs: dict[str, Any] = {}
        if logical_type == LogicalOperatorType.SCAN:
            table = self._extract_table(details) or self._view_name(details)
            if table:
                kwargs["table_name"] = table
        cleaned = self._clean(details)
        kwargs.update(self._extract_fields(logical_type, name, cleaned))
        if self._flavor_is_datafusion:
            if logical_type != LogicalOperatorType.SCAN and "projection" in self._fields(cleaned):
                kwargs["projection_expressions"] = _list_after(cleaned, "projection=") or None
        else:
            final_aggregate = logical_type == LogicalOperatorType.AGGREGATE and not re.search(
                r"functions=\[(?:partial_|merge_)", details
            )
            if final_aggregate or logical_type == LogicalOperatorType.SORT:
                outputs = [self._output_column(item) for item in _list_after(details, "output=")]
                if outputs:
                    kwargs["projection_expressions"] = outputs
            elif logical_type == LogicalOperatorType.PROJECT and self._clock_definitions:
                self._restore_clock_expressions(details, kwargs)
            elif step := self._STEP_RE.match(name):
                kwargs["projection_expressions"] = [self._step_arguments(step.group(1), details)]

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

    def _extract_scan_filters(self, details: str) -> list[str]:
        filters = []
        for listed in self._METADATA_FILTERS_RE.findall(details):
            items = _items(listed)
            if items and items[-1].endswith("..."):
                self._filters_truncated = True
                items[-1] = "..."
            filters.extend(items)
        if condition := scan_predicate(details):
            filters.append(condition)
        return filters

    def _extract_scan_columns(self, details: str) -> list[str]:
        if self._flavor_is_datafusion:
            return [_without_self_alias(item) for item in _list_after(details, "projection=")]
        columns = self._SCAN_COLUMNS_RE.match(details)
        return _list_after(details, columns.group(0)) if columns else []

    def _extract_fields(self, logical_type: LogicalOperatorType, name: str, details: str) -> dict[str, Any]:
        rest = details[len(name) :].removeprefix(":").strip()
        fields = self._fields(details)
        kwargs: dict[str, Any] = {}
        sort_items: list[str] = []
        limit = re.search(r"\b(?:fetch|limit)=(\d+)", details)
        offset = re.search(r"\b(?:skip|offset)=(\d+)", details)

        if logical_type == LogicalOperatorType.SCAN:
            filters = self._extract_scan_filters(details)
            if filters:
                kwargs["filter_expressions"] = filters
            kwargs["projection_expressions"] = self._extract_scan_columns(details) or None
        elif logical_type == LogicalOperatorType.PROJECT:
            columns = _list_after(details, f"{name} ") or _list_after(details, f"{name}: expr=")
            kwargs["projection_expressions"] = columns or None
        elif logical_type == LogicalOperatorType.FILTER:
            condition = re.split(r", (?:projection|fetch)=", rest)[0]
            if condition:
                kwargs["filter_expressions"] = [condition]
        elif logical_type == LogicalOperatorType.JOIN:
            kwargs.update(self._extract_join(name, rest, fields))
        elif logical_type == LogicalOperatorType.AGGREGATE:
            keys = _list_after(details, "keys=") or _list_after(details, "gby=")
            keys = [re.sub(r" as [^ ]+$", "", key) for key in keys]
            if keys:
                kwargs["group_by_keys"] = keys
            aggregates = _list_after(details, "functions=") or _list_after(details, "aggr=")
            if aggregates:
                kwargs["aggregation_functions"] = aggregates
        elif logical_type == LogicalOperatorType.SORT:
            sort_items = (
                _list_after(details, "orderBy=")
                or _list_after(details, "sortOrder=")
                or _list_after(details, "expr=")
                or _list_after(details, f"{name}: ")
                or _list_after(details, f"{name} ")
            )
        elif logical_type == LogicalOperatorType.LIMIT:
            positional = re.match(r"(\d+)(?:, (\d+))?$", rest)
            if positional:
                limit = re.match(r"(\d+)", rest)
                offset = re.match(r"\d+, (\d+)", rest)
        elif logical_type == LogicalOperatorType.WINDOW:
            functions = _list_after(details, "wdw=") or _list_after(details, f"{name} ")
            if functions:
                kwargs["aggregation_functions"] = [
                    function.split(": Field ")[0] for function in functions if not function.startswith("frame: ")
                ]

        if sort_items:
            kwargs["sort_keys"] = [sort_key(item) for item in sort_items]
        if limit:
            kwargs["limit_count"] = int(limit.group(1))
        if offset:
            kwargs["offset_count"] = int(offset.group(1))
        return kwargs

    @staticmethod
    def _extract_join(name: str, rest: str, fields: dict[str, str]) -> dict[str, Any]:
        join_type: str | None = None
        conditions: list[str] = []
        if name.endswith("Exec"):
            join_type = fields.get("join_type")
            for pair in _items(fields.get("on", "").removeprefix("[").removesuffix("]")):
                conditions.append(" = ".join(_items(pair.removeprefix("(").removesuffix(")"))))
            if "filter" in fields:
                conditions.append(fields["filter"])
            if NULLS_EQUAL in rest:
                conditions.append(NULLS_EQUAL)
        else:
            keys: list[list[str]] = []
            for part in _items(rest):
                if part.startswith("["):
                    keys.append(_items(part[1:-1]))
                elif part.lower() in _JOIN_TYPES or part.startswith("ExistenceJoin"):
                    join_type = part
                elif part not in ("BuildLeft", "BuildRight", "true", "false") and not part.startswith("isSkewJoin="):
                    conditions.append(part)
            flags = [part for part in _items(rest) if part in ("true", "false")]
            if "BroadcastHashJoin" in name and flags[:1] == ["true"]:
                conditions.append("NullAware: true")
            if len(keys) == 2 and len(keys[0]) == len(keys[1]):
                conditions = [f"{left} = {right}" for left, right in zip(*keys, strict=True)] + conditions
        kwargs: dict[str, Any] = {}
        if join_type:
            kwargs["join_type"] = _JOIN_TYPES.get(join_type.lower(), join_type)
        elif name in ("CrossJoinExec", "CartesianProduct"):
            kwargs["join_type"] = JoinType.CROSS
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
    def _logical_table_names(explain_output: str) -> set[str]:
        names: set[str] = set()
        section = explain_output.split("== Optimized Logical Plan ==", 1)[-1].split("== Physical Plan ==", 1)[0]
        lines = section.splitlines()
        for index, line in enumerate(lines):
            scan = re.match(r"(\s*)TableScan: (\S+)", line)
            if not scan:
                continue
            if re.fullmatch(r"[A-Za-z_]\w*", scan.group(2)):
                names.add(scan.group(2))
                continue
            indent = len(scan.group(1))
            for earlier in reversed(lines[:index]):
                alias = re.match(r"(\s*)SubqueryAlias: ((?!__)[A-Za-z_]\w*)\s*$", earlier)
                if alias and len(alias.group(1)) < indent:
                    names.add(alias.group(2))
                    break
        return names

    @classmethod
    def _name_file_scans(cls, root: LogicalOperator, logical_tables: set[str]) -> None:
        scans: list[tuple[LogicalOperator, str | None, str]] = []
        stack = [root]
        while stack:
            node = stack.pop()
            stack.extend(node.children)
            if node.operator_type != LogicalOperatorType.SCAN or node.table_name or node.physical_operator is None:
                continue
            files = cls._FILE_GROUPS_RE.search(node.physical_operator.platform_metadata.get("details") or "")
            if not files:
                continue
            *directories, filename = re.sub(r":\d+\.\.\d+$", "", files.group(1)).split("/")
            stem = re.sub(r"\.\d+$", "", filename.rsplit(".", 1)[0])
            directory = next((part for part in reversed(directories) if part and "=" not in part), None)
            if directory:
                directory = cls._UUID_SUFFIX_RE.sub("", directory)
            scans.append((node, directory, stem))
        if not scans:
            return
        unmatched = []
        for node, directory, stem in scans:
            matched = next((name for name in (directory, stem) if name in logical_tables), None)
            if matched:
                node.table_name = matched
            else:
                unmatched.append((node, directory, stem))
        unused = logical_tables - {node.table_name for node, _, _ in scans}
        if len(unmatched) == 1 and len(unused) == 1:
            unmatched[0][0].table_name = next(iter(unused))
            return
        directories_seen = {directory for _, directory, _ in scans}
        per_table_directories = len(scans) > 1 and len(directories_seen) == len(scans)
        for node, directory, stem in unmatched:
            if directory and (per_table_directories or not stem or cls._PART_FILE_RE.match(stem)):
                node.table_name = directory
            else:
                node.table_name = stem or None

    @staticmethod
    def _extract_table(details: str) -> str | None:
        if SparkQueryPlanParser._FILE_GROUPS_RE.search(details):
            return None
        if SparkQueryPlanParser._FILE_SCAN_RE.match(details):
            location = SparkQueryPlanParser._LOCATION_RE.search(details)
            if not location or "..." in location.group(1):
                return None
            filename = location.group(1).rstrip("/").rsplit("/", 1)[-1]
            return filename.rsplit(".", 1)[0]
        match = re.search(r"(?:FileScan|Scan)\s+\w+\s+([A-Za-z_][\w.]*)", details)
        if match:
            return match.group(1)
        dotted = re.search(r"\b([A-Za-z_]\w*\.[A-Za-z_][\w.]*)", details)
        return dotted.group(1) if dotted else None
