from __future__ import annotations

import re
from typing import Any, NoReturn

from benchbox.core.errors import PlanParseError
from benchbox.core.query_plans.parsers.base import QueryPlanParser
from benchbox.core.results.query_plan_models import LogicalOperator, LogicalOperatorType, QueryPlanDAG

_SCAN_RE = re.compile(r"^(?:Parquet|Csv|Ipc|NDJson) SCAN \[(.+)\]$")
_MORE_SOURCES_RE = re.compile(r", \.\.\. \d+ other sources?$")
_FRAME_PROJECT_RE = re.compile(r"^; PROJECT(\[.*\])? (\*|\d+)/(\d+) COLUMNS$")
_SCAN_COLUMNS_RE = re.compile(r"^PROJECT (\*|\d+)/(\d+) COLUMNS$")
_ESTIMATE_RE = re.compile(r"^ESTIMATED ROWS: \d+$")
_HEAD_SLICE_RE = re.compile(r"^SLICE: Positive \{ offset: (\d+), len: (\d+) \}$")
_TAIL_SLICE_RE = re.compile(r"^SLICE: Negative \{ offset_from_end: (\d+), len: (\d+) \}$")
_SLICE_NODE_RE = re.compile(r"^SLICE\[offset: (-?\d+), len: (\d+)\]$")
_SIMPLE_RE = re.compile(r"^simple π (\d+)/(\d+) (\[.*\])$")
_UNIQUE_RE = re.compile(
    r"^UNIQUE\[maintain_order: (true|false), keep_strategy: (First|Last|Any|None)\] BY (None|Some\((\[.*\])\))$"
)
_CACHE_RE = re.compile(r"^CACHE\[id: (.+)\]$")
_AGGREGATE_RE = re.compile(r"^AGGREGATE\[maintain_order: (true|false)\]$")
_QUOTED_RE = re.compile(r'''((?:\bcol|\.alias|\.field)\(\[?(?:"(?:[^"\\]|\\.)*"(?:, )?)+)|"((?:[^"\\]|\\.)*)"''')
_JOIN_RE = re.compile(r"^(INNER|LEFT|RIGHT|FULL|SEMI|ANTI|CROSS) JOIN:$")
_UNION_RE = re.compile(r"^(SLICED )?UNION\[maintain_order: (true|false)\](?:: \((-?\d+), (\d+)\))?$")

_OPENERS = {"[": "]", "(": ")", "{": "}"}
_CLOSERS = frozenset(_OPENERS.values())


def _quote_literals(expression: str) -> str:
    return _QUOTED_RE.sub(lambda match: match[1] or "'" + match[2].replace("'", "''") + "'", expression)


def _ordering(maintain_order: str) -> list[str] | None:
    return ["maintain_order"] if maintain_order == "true" else None


class PolarsQueryPlanParser(QueryPlanParser):
    def __init__(self) -> None:
        super().__init__("polars")

    def _parse_impl(self, query_id: str, explain_output: str) -> QueryPlanDAG:
        self._lines = [
            (len(line) - len(line.lstrip()), line.strip()) for line in explain_output.split("\n") if line.strip()
        ]
        self._position = 0
        self._caches: dict[str, str] = {}
        root = self._parse_node()
        if self._position != len(self._lines):
            self._fail(f"unexpected line after the plan: {self._peek()!r}")
        return QueryPlanDAG(query_id=query_id, platform=self.platform_name, logical_root=root)

    def _fail(self, message: str) -> NoReturn:
        raise PlanParseError(
            query_id=self._current_query_id,
            platform=self.platform_name,
            error_message=message,
            explain_sample=self._get_explain_sample(),
        )

    def _peek(self) -> str:
        return self._lines[self._position][1] if self._position < len(self._lines) else ""

    def _next(self) -> str:
        if self._position >= len(self._lines):
            self._fail("plan text ends before the plan is complete")
        text = self._lines[self._position][1]
        self._position += 1
        return text

    def _expect(self, expected: str) -> None:
        found = self._next()
        if found != expected:
            self._fail(f"expected {expected!r}, found {found!r}")

    def _split(self, text: str) -> tuple[list[str], str]:
        if not text.startswith("["):
            self._fail(f"expected a bracketed list: {text!r}")
        items: list[str] = []
        stack: list[str] = []
        start = 1
        quoted = escaped = False
        for index, char in enumerate(text):
            if quoted:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    quoted = False
            elif char == '"':
                quoted = True
            elif char in _OPENERS:
                stack.append(_OPENERS[char])
            elif char in _CLOSERS:
                if not stack or stack.pop() != char:
                    self._fail(f"unbalanced brackets: {text!r}")
                if not stack:
                    if item := text[start:index].strip():
                        items.append(item)
                    return items, text[index + 1 :]
            elif char == "," and len(stack) == 1:
                items.append(text[start:index].strip())
                start = index + 1
        self._fail(f"unterminated list: {text!r}")

    def _list(self, text: str) -> list[str]:
        items, rest = self._split(text)
        if rest.strip():
            self._fail(f"unexpected text after a list: {rest!r}")
        return items

    def _expression(self, text: str) -> str:
        self._list(f"[{text}]")
        return _quote_literals(text)

    def _expressions(self, text: str) -> list[str]:
        return [_quote_literals(item) for item in self._list(text)]

    def _node(
        self, operator_type: LogicalOperatorType, children: list[LogicalOperator], **fields: Any
    ) -> LogicalOperator:
        return self._create_logical_operator(operator_type, children=children, **fields)

    def _limit(self, child: LogicalOperator, offset: int, length: int) -> LogicalOperator:
        return self._node(LogicalOperatorType.LIMIT, [child], limit_count=length, offset_count=offset or None)

    def _parse_node(self) -> LogicalOperator:
        indent = self._lines[self._position][0] if self._position < len(self._lines) else 0
        line = self._next()
        if match := _SCAN_RE.match(line):
            return self._parse_scan(match.group(1))
        if line.startswith("DF "):
            return self._parse_frame(line[len("DF ") :])
        if match := _JOIN_RE.match(line):
            return self._parse_join(match.group(1))
        if match := _UNION_RE.match(line):
            return self._parse_union(line, match)
        if line.startswith("FILTER "):
            predicate = self._expression(line[len("FILTER ") :])
            self._expect("FROM")
            return self._node(LogicalOperatorType.FILTER, [self._parse_node()], filter_expressions=[predicate])
        if line.startswith("SELECT "):
            expressions = self._expressions(line[len("SELECT ") :])
            return self._node(LogicalOperatorType.PROJECT, [self._parse_node()], projection_expressions=expressions)
        if match := _SIMPLE_RE.match(line):
            selected, total, listed = match.groups()
            columns = [*self._list(listed), f"#{selected} of #{total} columns"]
            return self._node(LogicalOperatorType.PROJECT, [self._parse_node()], projection_expressions=columns)
        if line == "WITH_COLUMNS:":
            expressions = ["*", *self._expressions(self._next())]
            return self._node(LogicalOperatorType.PROJECT, [self._parse_node()], projection_expressions=expressions)
        if match := _AGGREGATE_RE.match(line):
            return self._parse_aggregate(match.group(1))
        if line.startswith("SORT BY "):
            return self._parse_sort(line[len("SORT BY ") :])
        if match := _SLICE_NODE_RE.match(line):
            return self._limit(self._parse_node(), int(match.group(1)), int(match.group(2)))
        if match := _UNIQUE_RE.match(line):
            order, keep, subset, columns = match.groups()
            keys = None if subset == "None" else self._list(columns)
            return self._node(
                LogicalOperatorType.AGGREGATE,
                [self._parse_node()],
                group_by_keys=keys or ["*"],
                aggregation_functions=[f"unique(keep={keep})"],
                projection_expressions=_ordering(order),
            )
        if match := _CACHE_RE.match(line):
            return self._parse_cache(match.group(1), indent)
        self._fail(f"unrecognised plan line: {line!r}")

    def _parse_frame(self, text: str) -> LogicalOperator:
        columns, rest = self._split(text)
        match = _FRAME_PROJECT_RE.match(rest)
        if match is None:
            self._fail(f"unrecognised in-memory scan: {text!r}")
        chosen, selected, total = match.groups()
        if chosen is not None:
            columns = self._list(chosen)
        return self._node(
            LogicalOperatorType.SCAN, [], projection_expressions=[*columns, f"#{selected} of #{total} columns"]
        )

    def _parse_scan(self, sources: str) -> LogicalOperator:
        first = _MORE_SOURCES_RE.sub("", sources)
        table = re.split(r"[/\\]", first)[-1].split(".")[0]
        columns = _SCAN_COLUMNS_RE.match(self._next())
        if columns is None:
            self._fail("scan without a PROJECT line")
        selected, total = columns.groups()
        filters: list[str] = []
        window: tuple[int, int] | None = None
        while line := self._peek():
            if line.startswith("SELECTION: "):
                filters.append(self._expression(line[len("SELECTION: ") :]))
            elif match := _HEAD_SLICE_RE.match(line):
                window = int(match.group(1)), int(match.group(2))
            elif match := _TAIL_SLICE_RE.match(line):
                window = -int(match.group(1)), int(match.group(2))
            elif not _ESTIMATE_RE.match(line):
                break
            self._position += 1
        scan = self._node(
            LogicalOperatorType.SCAN,
            [],
            table_name=None if table.startswith("<") else table,
            filter_expressions=filters or None,
            projection_expressions=None if selected == "*" else [f"#{selected} of #{total} columns"],
        )
        return scan if window is None else self._limit(scan, *window)

    def _parse_join(self, kind: str) -> LogicalOperator:
        properties: dict[str, Any] = {}
        residual: list[str] | None = None
        if self._peek().startswith("BUILD SIDE: "):
            properties["build_side"] = self._next()[len("BUILD SIDE: ") :]
        if self._peek().startswith("FUSED PREDICATE: "):
            residual = [self._expression(self._next()[len("FUSED PREDICATE: ") :])]
        left_keys, left = self._parse_join_side("LEFT PLAN ON: ")
        right_keys, right = self._parse_join_side("RIGHT PLAN ON: ")
        self._expect(f"END {kind} JOIN")
        if len(left_keys) != len(right_keys):
            self._fail("join sides have different numbers of keys")
        return self._node(
            LogicalOperatorType.JOIN,
            [left, right],
            join_type=self._harmonize_join_type(kind),
            join_conditions=[f"{lhs} = {rhs}" for lhs, rhs in zip(left_keys, right_keys)] or None,
            filter_expressions=residual,
            properties=properties,
        )

    def _parse_join_side(self, header: str) -> tuple[list[str], LogicalOperator]:
        line = self._next()
        if not line.startswith(header):
            self._fail(f"expected {header!r}, found {line!r}")
        return self._expressions(line[len(header) :]), self._parse_node()

    def _parse_union(self, header: str, match: re.Match[str]) -> LogicalOperator:
        sliced, order, offset, length = match.groups()
        if bool(sliced) != (length is not None):
            self._fail(f"unrecognised union header: {header!r}")
        inputs: list[LogicalOperator] = []
        while self._peek() == f"PLAN {len(inputs)}:":
            self._position += 1
            inputs.append(self._parse_node())
        self._expect(f"END {header}")
        if not inputs:
            self._fail("union without inputs")
        union = self._node(LogicalOperatorType.UNION, inputs, projection_expressions=_ordering(order))
        return union if length is None else self._limit(union, int(offset), int(length))

    def _parse_aggregate(self, order: str) -> LogicalOperator:
        functions, rest = self._split(self._next())
        if not rest.startswith(" BY "):
            self._fail(f"aggregate without a BY list: {rest!r}")
        keys = self._list(rest[len(" BY ") :])
        self._expect("FROM")
        return self._node(
            LogicalOperatorType.AGGREGATE,
            [self._parse_node()],
            aggregation_functions=[_quote_literals(item) for item in functions] or None,
            group_by_keys=[_quote_literals(item) for item in keys] or None,
            projection_expressions=_ordering(order),
        )

    def _parse_sort(self, text: str) -> LogicalOperator:
        options: dict[str, str] = {}
        items, rest = self._split(text)
        if rest.strip():
            for item in items:
                name, separator, value = item.partition(": ")
                if not separator or name not in {"slice", "maintain_order", "descending", "nulls_last"}:
                    self._fail(f"unrecognised sort option: {item!r}")
                options[name] = value
            items = self._list(rest.strip())
        descending = self._sort_flags(options.get("descending"), len(items))
        nulls_last = self._sort_flags(options.get("nulls_last"), len(items))
        sort_keys = []
        for expression, reverse, last in zip(items, descending, nulls_last):
            expression = _quote_literals(expression)
            sort_keys.append(
                {"expr": f"{expression} NULLS LAST" if last else expression, "direction": "DESC" if reverse else "ASC"}
            )
        node = self._node(
            LogicalOperatorType.SORT,
            [self._parse_node()],
            sort_keys=sort_keys,
            projection_expressions=_ordering(options.get("maintain_order", "false")),
        )
        if window := options.get("slice"):
            match = re.match(r"^\((-?\d+), (\d+)(?:, dynamic_pred: [^,()]+)?\)$", window)
            if match is None:
                self._fail(f"unrecognised sort slice: {window!r}")
            return self._limit(node, int(match.group(1)), int(match.group(2)))
        return node

    def _sort_flags(self, value: str | None, count: int) -> list[bool]:
        if value is None:
            return [False] * count
        flags = self._list(value)
        if len(flags) == 1:
            flags *= count
        if len(flags) != count or any(flag not in {"true", "false"} for flag in flags):
            self._fail(f"sort flags do not match the sort keys: {value!r}")
        return [flag == "true" for flag in flags]

    def _parse_cache(self, cache_id: str, indent: int) -> LogicalOperator:
        has_body = self._position < len(self._lines) and self._lines[self._position][0] > indent
        name = self._caches.get(cache_id)
        if name is None:
            if not has_body:
                self._fail("cache reference without a preceding cached plan")
            name = self._caches[cache_id] = f"cache_{len(self._caches)}"
        children = [self._parse_node()] if has_body else []
        return self._node(LogicalOperatorType.CTE, children, table_name=name)
