from __future__ import annotations

import json
import logging
import re
from typing import Any, NamedTuple

from benchbox.core.query_plans.parsers.base import QueryPlanParser
from benchbox.core.query_plans.parsers.text import sort_key, split_top_level
from benchbox.core.results.query_plan_models import (
    JoinType,
    LogicalOperator,
    LogicalOperatorType,
    QueryPlanDAG,
)

logger = logging.getLogger(__name__)

_STAGE_PREFIX_RE = re.compile(r"^S([0-9A-F]+):\s*", re.IGNORECASE)
_STAGE_OUTPUT_PREFIX = "__stage"
_VARIABLE_RE = re.compile(r"\$\d+")
_JOIN_HEADER_RE = re.compile(
    r"^(?:(?:INNER|LEFT|RIGHT|FULL|CROSS|OUTER|ANTI|SEMI|HASH|MERGE|BROADCAST)\s+)*"
    r"(?:JOIN|CROSS)(?:\s+EACH\s+WITH\s+(?:ALL|EACH))?(?=\s|$)",
    re.IGNORECASE,
)
_STAGE_OPERATIONS = frozenset(
    {
        LogicalOperatorType.SCAN,
        LogicalOperatorType.JOIN,
        LogicalOperatorType.AGGREGATE,
        LogicalOperatorType.SORT,
        LogicalOperatorType.LIMIT,
        LogicalOperatorType.FILTER,
        LogicalOperatorType.PROJECT,
        LogicalOperatorType.UNION,
        LogicalOperatorType.WINDOW,
    }
)


class _StageStep(NamedTuple):
    kind: str
    logical_type: LogicalOperatorType
    fields: dict[str, Any]
    variables: set[str]


class _StepInput(NamedTuple):
    operator: LogicalOperator
    variables: set[str]


class BigQueryQueryPlanParser(QueryPlanParser):
    _OPERATOR_KEYWORDS: tuple[tuple[str, LogicalOperatorType], ...] = (
        ("join", LogicalOperatorType.JOIN),
        ("aggregate", LogicalOperatorType.AGGREGATE),
        ("sort", LogicalOperatorType.SORT),
        ("orderby", LogicalOperatorType.SORT),
        ("limit", LogicalOperatorType.LIMIT),
        ("filter", LogicalOperatorType.FILTER),
        ("input", LogicalOperatorType.SCAN),
        ("read", LogicalOperatorType.SCAN),
        ("output", LogicalOperatorType.PROJECT),
        ("write", LogicalOperatorType.PROJECT),
        ("compute", LogicalOperatorType.PROJECT),
        ("project", LogicalOperatorType.PROJECT),
        ("union", LogicalOperatorType.UNION),
        ("analytic", LogicalOperatorType.WINDOW),
        ("window", LogicalOperatorType.WINDOW),
    )

    def __init__(self):
        super().__init__("bigquery")

    def _parse_impl(self, query_id: str, explain_output: str) -> QueryPlanDAG:
        if not explain_output or not explain_output.strip():
            raise ValueError("Empty query plan")

        try:
            payload = json.loads(explain_output)
        except json.JSONDecodeError as exc:
            raise ValueError(f"BigQuery query plan is not valid JSON: {exc}") from exc

        stages = self._extract_stages(payload)
        if not stages:
            raise ValueError("No stages found in BigQuery query plan")

        by_id = {self._stage_id(stage): stage for stage in stages}
        root_id = self._find_root_id(stages, by_id)
        root = self._build_operator(by_id[root_id], by_id, visited=set())

        return QueryPlanDAG(
            query_id=query_id,
            platform=self.platform_name,
            logical_root=root,
            raw_explain_output=explain_output,
        )

    @staticmethod
    def _extract_stages(payload: Any) -> list[dict[str, Any]]:
        if isinstance(payload, dict):
            payload = payload.get("queryPlan") or payload.get("query_plan") or []
        if not isinstance(payload, list):
            return []
        return [stage for stage in payload if isinstance(stage, dict)]

    @staticmethod
    def _stage_id(stage: dict[str, Any]) -> str:
        return str(stage.get("id", stage.get("name", "")))

    @classmethod
    def _input_ids(cls, stage: dict[str, Any]) -> list[str]:
        inputs = stage.get("inputStages")
        if inputs is None:
            inputs = stage.get("input_stages")
        if inputs is None:
            return []
        if not isinstance(inputs, list):
            inputs = [inputs]
        return [str(item) for item in inputs]

    def _find_root_id(self, stages: list[dict[str, Any]], by_id: dict[str, dict[str, Any]]) -> str:
        referenced: set[str] = set()
        for stage in stages:
            referenced.update(self._input_ids(stage))
        roots = [self._stage_id(stage) for stage in stages if self._stage_id(stage) not in referenced]
        if not roots:
            return max(by_id, key=self._numeric_sort_key)
        if len(roots) == 1:
            return roots[0]
        return max(roots, key=lambda rid: (self._reachable_count(rid, by_id), self._numeric_sort_key(rid)))

    def _reachable_count(self, stage_id: str, by_id: dict[str, dict[str, Any]]) -> int:
        seen: set[str] = set()
        stack = [stage_id]
        while stack:
            current = stack.pop()
            if current in seen or current not in by_id:
                continue
            seen.add(current)
            stack.extend(self._input_ids(by_id[current]))
        return len(seen)

    @staticmethod
    def _numeric_sort_key(stage_id: str) -> tuple[int, str]:
        digits = re.findall(r"\d+", stage_id)
        return (int(digits[0]), stage_id) if digits else (1 << 30, stage_id)

    def _build_operator(
        self,
        stage: dict[str, Any],
        by_id: dict[str, dict[str, Any]],
        visited: set[str],
    ) -> LogicalOperator:
        stage_id = self._stage_id(stage)
        visited = visited | {stage_id}

        child_ids = [cid for cid in self._input_ids(stage) if cid in by_id and cid not in visited]
        child_ids.sort(key=self._numeric_sort_key)
        children = [self._build_operator(by_id[cid], by_id, visited) for cid in child_ids]

        name = _STAGE_PREFIX_RE.sub("", str(stage.get("name", ""))).strip()
        substeps = self._collect_substeps(stage)
        outputs = [self._stage_output(by_id[cid]) for cid in child_ids]
        root = self._apply_steps(self._stage_steps(stage), list(zip(outputs, children)))

        physical_op = self._create_physical_operator(
            name or "Unknown",
            properties=self._stage_metrics(stage),
            platform_metadata={
                "stage_id": stage.get("id"),
                "status": stage.get("status"),
                "substeps": substeps or None,
            },
        )
        if root:
            root.physical_operator = physical_op
            return root

        logical_type, kwargs = self._named_operation(name, stage, substeps)
        return self._create_logical_operator(
            operator_type=logical_type,
            children=children,
            physical_operator=physical_op,
            **kwargs,
        )

    def _apply_steps(
        self, steps: list[_StageStep], stage_inputs: list[tuple[str | None, LogicalOperator]]
    ) -> LogicalOperator | None:
        read = {
            table
            for step in steps
            if (table := step.fields.get("table_name")) and table.startswith(_STAGE_OUTPUT_PREFIX)
        }
        if len(read) == len(stage_inputs) == 1 and stage_inputs[0][0] is None:
            stage_inputs = [(next(iter(read)), stage_inputs[0][1])]
        unread = {output: operator for output, operator in stage_inputs if output in read}
        pending = [_StepInput(operator, set()) for output, operator in stage_inputs if output not in read]
        joins_left = sum(step.logical_type == LogicalOperatorType.JOIN for step in steps)
        root = None
        for step in steps:
            is_scan = step.logical_type == LogicalOperatorType.SCAN
            if is_scan and step.fields["table_name"] in read:
                operator = unread.pop(step.fields["table_name"], None)
                if "projection_expressions" in step.fields or "filter_expressions" in step.fields:
                    if operator is None:
                        raise ValueError("BigQuery READ expressions have no unique input stage")
                    operator = self._stage_read(step, operator)
                    root = operator
                if operator is not None:
                    pending.append(_StepInput(operator, step.variables))
                continue
            joins_left -= step.logical_type == LogicalOperatorType.JOIN
            taken = [] if is_scan else self._step_inputs(step, pending, joins_left)
            root = self._create_logical_operator(
                operator_type=step.logical_type,
                children=[pending[index].operator for index in taken],
                physical_operator=self._create_physical_operator(step.kind, properties={}, platform_metadata={}),
                **step.fields,
            )
            variables = step.variables.union(*(pending[index].variables for index in taken))
            position = taken[0] if taken else len(pending)
            pending = [item for index, item in enumerate(pending) if index not in taken]
            pending.insert(position, _StepInput(root, variables))
        if root:
            root.children = [*(item.operator for item in pending if item.operator is not root), *root.children]
        return root

    def _stage_read(self, step: _StageStep, source: LogicalOperator) -> LogicalOperator:
        return self._create_logical_operator(
            operator_type=LogicalOperatorType.PROJECT
            if "projection_expressions" in step.fields
            else LogicalOperatorType.FILTER,
            children=[source],
            physical_operator=self._create_physical_operator(step.kind, properties={}, platform_metadata={}),
            filter_expressions=step.fields.get("filter_expressions"),
            projection_expressions=step.fields.get("projection_expressions"),
        )

    @staticmethod
    def _step_inputs(step: _StageStep, pending: list[_StepInput], joins_left: int) -> list[int]:
        indexes = list(range(len(pending)))
        if not joins_left:
            return indexes
        is_join = step.logical_type == LogicalOperatorType.JOIN
        by_order = indexes if is_join else indexes[::-1]
        referenced_first = sorted(by_order, key=lambda index: not pending[index].variables & step.variables)
        return sorted(referenced_first[: 2 if is_join else 1])

    @classmethod
    def _stage_output(cls, stage: dict[str, Any]) -> str | None:
        for substep in cls._collect_substeps(stage):
            if match := re.search(r"\bTO\s+(__stage\w+)", substep):
                return match.group(1)
        if label := _STAGE_PREFIX_RE.match(str(stage.get("name", ""))):
            return f"__stage{label[1]}_output"
        return None

    def _named_operation(
        self, name: str, stage: dict[str, Any], substeps: list[str]
    ) -> tuple[LogicalOperatorType, dict[str, Any]]:
        logical_type = self._map_operator_type(name, stage)
        if logical_type == LogicalOperatorType.SCAN:
            table = self._extract_table(substeps)
            if table and table.startswith(_STAGE_OUTPUT_PREFIX):
                return LogicalOperatorType.OTHER, {}
            return logical_type, {"table_name": table} if table else {}
        if logical_type == LogicalOperatorType.JOIN:
            return logical_type, self._join_fields(substeps)
        return logical_type, {}

    def _stage_steps(self, stage: dict[str, Any]) -> list[_StageStep]:
        result: list[_StageStep] = []
        steps = stage.get("steps")
        for step in steps if isinstance(steps, list) else []:
            if not isinstance(step, dict):
                continue
            kind = str(step.get("kind", "")).strip()
            logical_type = self._keyword_type(kind)
            if logical_type not in _STAGE_OPERATIONS:
                continue
            substeps = self._step_lines(step)
            if kind.upper() == "WRITE":
                substeps = [line for line in substeps if not line.upper().startswith(("TO ", "BY "))]
                if not substeps:
                    continue
            fields = self._step_fields(logical_type, substeps)
            if fields is not None:
                variables = set(_VARIABLE_RE.findall(" ".join(substeps)))
                result.append(_StageStep(kind, logical_type, fields, variables))
        return result

    def _step_fields(self, kind: LogicalOperatorType, lines: list[str]) -> dict[str, Any] | None:
        fields: dict[str, Any] = {}
        if kind == LogicalOperatorType.SCAN:
            if not (table := self._extract_table(lines)):
                return None
            fields["table_name"] = table
            if predicates := [line[6:] for line in lines if line.startswith("WHERE ")]:
                fields["filter_expressions"] = predicates
            if columns := [line for line in lines if line.startswith("$")]:
                fields["projection_expressions"] = columns
        elif kind == LogicalOperatorType.JOIN:
            return self._join_fields(lines)
        elif kind == LogicalOperatorType.AGGREGATE:
            for line in lines:
                if line.startswith("GROUP BY "):
                    fields["group_by_keys"] = split_top_level(line[9:])
                else:
                    fields.setdefault("aggregation_functions", []).append(line)
        elif kind in (LogicalOperatorType.SORT, LogicalOperatorType.LIMIT):
            for line in lines:
                pattern = (
                    r"(?:(LIMIT|OFFSET)\s+)?(\d+)" if kind == LogicalOperatorType.LIMIT else r"(LIMIT|OFFSET)\s+(\d+)"
                )
                if match := re.fullmatch(pattern, line):
                    field = "offset_count" if match[1] == "OFFSET" else "limit_count"
                    if field in fields:
                        raise ValueError("BigQuery step repeats a row count")
                    fields[field] = int(match[2])
                elif kind == LogicalOperatorType.SORT:
                    fields.setdefault("sort_keys", []).extend(sort_key(key) for key in split_top_level(line))
                else:
                    raise ValueError("Unrecognized BigQuery LIMIT step")
            if kind == LogicalOperatorType.LIMIT and "limit_count" not in fields:
                raise ValueError("BigQuery LIMIT step has no row count")
        elif kind == LogicalOperatorType.FILTER and lines:
            fields["filter_expressions"] = lines
        elif kind in (LogicalOperatorType.PROJECT, LogicalOperatorType.WINDOW) and lines:
            fields["projection_expressions"] = lines
        return fields

    @staticmethod
    def _step_lines(step: dict[str, Any]) -> list[str]:
        items = step.get("substeps")
        return [text for item in items if (text := str(item).strip())] if isinstance(items, list) else []

    @classmethod
    def _collect_substeps(cls, stage: dict[str, Any]) -> list[str]:
        steps = stage.get("steps")
        substeps: list[str] = []
        if isinstance(steps, list):
            for step in steps:
                if not isinstance(step, dict):
                    continue
                kind = str(step.get("kind", "")).strip()
                for text in cls._step_lines(step):
                    substeps.append(f"{kind}: {text}" if kind else text)
        return substeps

    @classmethod
    def _keyword_type(cls, text: str) -> LogicalOperatorType:
        normalized = text.lower().replace(" ", "").replace("_", "")
        for keyword, logical_type in cls._OPERATOR_KEYWORDS:
            if keyword in normalized:
                return logical_type
        return LogicalOperatorType.OTHER

    @classmethod
    def _map_operator_type(cls, name: str, stage: dict[str, Any]) -> LogicalOperatorType:
        named = cls._keyword_type(name)
        steps = stage.get("steps")
        if named != LogicalOperatorType.OTHER or not isinstance(steps, list):
            return named
        return cls._keyword_type(" ".join(str(step.get("kind", "")) for step in steps if isinstance(step, dict)))

    @staticmethod
    def _extract_table(substeps: list[str]) -> str | None:
        for step in substeps:
            match = re.search(r"FROM\s+([\w$.`-]+)", step, re.IGNORECASE)
            if match:
                return match.group(1).strip("`")
        return None

    @staticmethod
    def _join_fields(lines: list[str]) -> dict[str, Any]:
        fields: dict[str, Any] = {}
        for line in lines:
            if header := _JOIN_HEADER_RE.match(line):
                tokens = header[0].lower().split()
                for kind in (
                    JoinType.ANTI,
                    JoinType.SEMI,
                    JoinType.LEFT,
                    JoinType.RIGHT,
                    JoinType.FULL,
                    JoinType.CROSS,
                    JoinType.INNER,
                ):
                    if kind.value in tokens:
                        fields["join_type"] = kind
                        break
                line = line[header.end() :].strip()
            if line:
                condition = re.sub(r"^ON\s+", "", line, flags=re.IGNORECASE)
                fields.setdefault("join_conditions", []).append(condition)
        return fields

    @staticmethod
    def _stage_metrics(stage: dict[str, Any]) -> dict[str, Any]:
        metrics: dict[str, Any] = {}
        for json_key, prop in (
            ("recordsRead", "records_read"),
            ("records_read", "records_read"),
            ("recordsWritten", "records_written"),
            ("records_written", "records_written"),
        ):
            value = stage.get(json_key)
            if value is not None and prop not in metrics:
                try:
                    metrics[prop] = int(value)
                except (TypeError, ValueError):
                    metrics[prop] = value
        return metrics
