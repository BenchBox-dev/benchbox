from __future__ import annotations

import json
import logging
import re
from typing import Any

from benchbox.core.query_plans.parsers.base import QueryPlanParser
from benchbox.core.results.query_plan_models import (
    JoinType,
    LogicalOperator,
    LogicalOperatorType,
    QueryPlanDAG,
)

logger = logging.getLogger(__name__)

_STAGE_PREFIX_RE = re.compile(r"^S\d+:\s*", re.IGNORECASE)
_STAGE_OUTPUT_PREFIX = "__stage"
_STAGE_OPERATIONS = frozenset(
    {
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
        operations = self._stage_operations(stage)
        if operations:
            for kind, logical_type, fields in operations[:-1]:
                operator = self._create_logical_operator(
                    operator_type=logical_type,
                    children=[] if logical_type == LogicalOperatorType.SCAN else children,
                    physical_operator=self._create_physical_operator(kind, properties={}, platform_metadata={}),
                    **fields,
                )
                children = [*children, operator] if logical_type == LogicalOperatorType.SCAN else [operator]
            _, logical_type, kwargs = operations[-1]
        else:
            logical_type, kwargs = self._named_operation(name, stage, substeps)

        physical_op = self._create_physical_operator(
            name or "Unknown",
            properties=self._stage_metrics(stage),
            platform_metadata={
                "stage_id": stage.get("id"),
                "status": stage.get("status"),
                "substeps": substeps or None,
            },
        )

        return self._create_logical_operator(
            operator_type=logical_type,
            children=children,
            physical_operator=physical_op,
            **kwargs,
        )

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
            return logical_type, {"join_type": self._classify_join_type(substeps)}
        return logical_type, {}

    def _stage_operations(self, stage: dict[str, Any]) -> list[tuple[str, LogicalOperatorType, dict[str, Any]]]:
        operations: list[tuple[str, LogicalOperatorType, dict[str, Any]]] = []
        steps = stage.get("steps")
        for step in steps if isinstance(steps, list) else []:
            if not isinstance(step, dict):
                continue
            kind = str(step.get("kind", "")).strip()
            substeps = self._collect_substeps({"steps": [step]})
            logical_type = self._keyword_type(kind)
            if logical_type == LogicalOperatorType.SCAN:
                table = self._extract_table(substeps)
                if table and not table.startswith(_STAGE_OUTPUT_PREFIX):
                    operations.append((kind, logical_type, {"table_name": table}))
            elif logical_type == LogicalOperatorType.JOIN:
                operations.append((kind, logical_type, {"join_type": self._classify_join_type(substeps)}))
            elif logical_type in _STAGE_OPERATIONS and kind.upper() != "WRITE":
                operations.append((kind, logical_type, {}))
        return operations

    @staticmethod
    def _collect_substeps(stage: dict[str, Any]) -> list[str]:
        steps = stage.get("steps")
        substeps: list[str] = []
        if isinstance(steps, list):
            for step in steps:
                if not isinstance(step, dict):
                    continue
                kind = str(step.get("kind", "")).strip()
                items = step.get("substeps")
                if isinstance(items, list):
                    for item in items:
                        text = str(item).strip()
                        if text:
                            substeps.append(f"{kind}: {text}" if kind else text)
                elif kind:
                    substeps.append(kind)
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
    def _classify_join_type(substeps: list[str]) -> JoinType:
        declared = " ".join(step.lower().partition(" on ")[0] for step in substeps if step.lower().startswith("join:"))
        for keyword, join_type in (
            ("anti", JoinType.ANTI),
            ("semi", JoinType.SEMI),
            ("left", JoinType.LEFT),
            ("right", JoinType.RIGHT),
            ("full", JoinType.FULL),
            ("cross", JoinType.CROSS),
        ):
            if keyword in declared:
                return join_type
        return JoinType.INNER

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
