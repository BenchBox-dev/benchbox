from __future__ import annotations

import json
import re
import urllib.request
from collections.abc import Callable, Sequence
from typing import Any

_NATIVE = re.compile(r"Transformer\b")
_PASS_THROUGH = re.compile(r"InputIteratorTransformer|WholeStageCodegenTransformer")
_SPARK = re.compile(
    r"^((Filter|Project|HashAggregate|ObjectHashAggregate|SortAggregate|Sort|SortMergeJoin|BroadcastHashJoin|"
    r"ShuffledHashJoin|BroadcastNestedLoopJoin|CartesianProduct|Window|WindowGroupLimit|Expand|Generate|"
    r"GlobalLimit|LocalLimit|CollectLimit|Coalesce|WriteFiles|Union|TakeOrderedAndProject)(\(.*\))?|"
    r"Scan (csv|parquet|text|json)\b.*|BatchScan\b.*)$"
)
_PAGE = 200

Fetch = Callable[[str], Any]


def http_fetch(base_url: str) -> Fetch:
    def fetch(path: str) -> Any:
        with urllib.request.urlopen(f"{base_url}/api/v1/applications{path}", timeout=300) as response:
            return json.load(response)

    return fetch


def executions_after(fetch: Fetch, mark: int) -> list[dict[str, Any]]:
    applications = fetch("")
    if len(applications) != 1:
        raise ValueError(f"expected one Spark application, found {len(applications)}")
    path = f"/{applications[0]['id']}/sql?details=true&planDescription=true&length={_PAGE}"
    found: list[dict[str, Any]] = []
    offset = 0
    while batch := fetch(f"{path}&offset={offset}"):
        found.extend(batch)
        offset += len(batch)
    if found and min(execution["id"] for execution in found) > mark + 1:
        raise ValueError("Spark no longer retains every execution of this run")
    return [execution for execution in found if execution["id"] > mark]


def last_execution_id(fetch: Fetch) -> int:
    return max((execution["id"] for execution in executions_after(fetch, -1)), default=-1)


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
