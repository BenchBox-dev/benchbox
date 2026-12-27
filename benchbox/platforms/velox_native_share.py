from __future__ import annotations

import json
import re
import urllib.request
from collections.abc import Callable, Sequence
from typing import Any

_NATIVE = re.compile(
    r"Transformer\b|^(VeloxColumnarWriteFiles|Columnar(Union|Coalesce|CollectLimit|PartialProject|WriteFiles))"
)
_PASS_THROUGH = re.compile(r"InputIteratorTransformer|WholeStageCodegenTransformer")
_SPARK = re.compile(
    r"^((Filter|Project|HashAggregate|ObjectHashAggregate|SortAggregate|Sort|SortMergeJoin|BroadcastHashJoin|"
    r"ShuffledHashJoin|BroadcastNestedLoopJoin|CartesianProduct|Window|WindowGroupLimit|Expand|Generate|"
    r"GlobalLimit|LocalLimit|CollectLimit|Coalesce|WriteFiles|Union|TakeOrderedAndProject)(\(.*\))?|"
    r"LocalTableScan|InMemoryTableScan|BatchEvalPython|ArrowEvalPython|"
    r"Scan (ExistingRDD|csv|parquet|text|json)\b.*|BatchScan\b.*)$"
)
_PAGE = 200

Fetch = Callable[[str], Any]


def http_fetch(base_url: str) -> Fetch:
    def fetch(path: str) -> Any:
        with urllib.request.urlopen(f"{base_url}/api/v1/applications{path}", timeout=300) as response:
            return json.load(response)

    return fetch


def _executions(fetch: Fetch) -> list[dict[str, Any]]:
    applications = fetch("")
    if len(applications) != 1:
        raise ValueError(f"expected one Spark application, found {len(applications)}")
    path = f"/{applications[0]['id']}/sql?details=true&planDescription=true&length={_PAGE}"
    found: list[dict[str, Any]] = []
    offset = 0
    while batch := fetch(f"{path}&offset={offset}"):
        found.extend(batch)
        offset += len(batch)
    return found


def executions_after(fetch: Fetch, mark: int) -> list[dict[str, Any]]:
    found = _executions(fetch)
    if found and min(execution["id"] for execution in found) > mark + 1:
        raise ValueError("Spark no longer retains every execution of this run")
    return [execution for execution in found if execution["id"] > mark]


def execution_holding(fetch: Fetch, token: str) -> int:
    for execution in reversed(_executions(fetch)):
        if token in execution.get("planDescription", ""):
            return execution["id"]
    raise ValueError("it does not list this run's statements, so it may belong to another server")


def native_share(executions: Sequence[dict[str, Any]]) -> float | None:
    native = spark = 0
    for execution in executions:
        if "_delta_log" in execution.get("planDescription", ""):
            continue
        for node in execution.get("nodes", []):
            name = re.sub(r"^\^\s*|\s*\(\d+\)$", "", node["nodeName"]).strip()
            if _NATIVE.search(name):
                native += not _PASS_THROUGH.search(name)
            elif _SPARK.match(name):
                spark += 1
    return round(native / (native + spark), 4) if native + spark else None
