from __future__ import annotations

import json
import re
import time
import urllib.request
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from http.client import HTTPException
from threading import Event, Lock, Thread
from typing import Any

_NATIVE = re.compile(r"Transformer\b|^(Velox)?Columnar")
_WRAPPER = re.compile(
    r"^(WholeStageCodegen|WholeStageCodegenTransformer|InputIteratorTransformer|InputAdapter|AdaptiveSparkPlan|"
    r"AQEShuffleRead|ReusedExchange|ReusedSubquery|Subquery|SubqueryBroadcast|ColumnarSubqueryBroadcast|"
    r"ColumnarToRow|RowToColumnar|VeloxColumnarToRow|RowToVeloxColumnar|VeloxResizeBatches|VeloxAppendBatches|"
    r"ShuffleQueryStage|BroadcastQueryStage|ResultQueryStage|TableCacheQueryStage|CommandResult|Execute .*)$"
)
_NATIVE_SCAN = re.compile(r"Scan\w*Transformer\b")
_SPARK_SCAN = re.compile(r"^Scan parquet\b")
_PAGE = 200
_SETTLE_ATTEMPTS = 20
_SETTLE_SECONDS = 0.5
_START_CANDIDATES = 50
UNREADABLE = (HTTPException, OSError, ValueError)

Fetch = Callable[[str], Any]


def http_fetch(base_url: str) -> Fetch:
    def fetch(path: str) -> Any:
        with urllib.request.urlopen(f"{base_url}/api/v1/applications{path}", timeout=30) as response:
            return json.load(response)

    return fetch


@dataclass
class Operators:
    native: int = 0
    other: Counter[str] = field(default_factory=Counter)
    native_scans: int = 0
    spark_scans: int = 0

    def add(self, more: Operators) -> None:
        self.native += more.native
        self.other += more.other
        self.native_scans += more.native_scans
        self.spark_scans += more.spark_scans

    def share(self) -> float | None:
        total = self.native + self.other.total()
        return round(self.native / total, 4) if total else None

    def scan_share(self) -> float | None:
        total = self.native_scans + self.spark_scans
        return round(self.native_scans / total, 4) if total else None


def count_operators(execution: dict[str, Any]) -> Operators:
    counted = Operators()
    if "_delta_log" in execution.get("planDescription", ""):
        return counted
    for node in execution.get("nodes", []):
        name = re.sub(r"^\^\s*|\s*\(\d+\)$", "", node["nodeName"]).strip()
        if _WRAPPER.match(name):
            continue
        counted.native_scans += bool(_NATIVE_SCAN.search(name))
        counted.spark_scans += bool(_SPARK_SCAN.match(name))
        if _NATIVE.search(name):
            counted.native += 1
        else:
            counted.other[name] += 1
    return counted


class ExecutionLog:
    def __init__(self, fetch: Fetch, interval: float = 5.0) -> None:
        self._fetch = fetch
        self._interval = interval
        self._lock = Lock()
        self._closed = Event()
        self._thread: Thread | None = None
        self._expected: dict[str, str] = {}
        self._seen: dict[int, Operators] = {}
        self._application = ""
        self._failure: Exception | None = None
        self.marks: dict[str, int] = {}

    def expect(self, token: str, phase: str) -> None:
        self._expected[token] = phase

    def confirm(self, token: str) -> None:
        phase = self._expected[token]
        for _ in range(_SETTLE_ATTEMPTS):
            with self._lock:
                if not self.marks:
                    self._find_start(token)
                else:
                    self._collect()
            if phase in self.marks:
                if self._thread is None:
                    self._thread = Thread(target=self._follow, daemon=True)
                    self._thread.start()
                return
            time.sleep(_SETTLE_SECONDS)
        raise ValueError("it does not list this run's statements, so it may belong to another server")

    def close(self) -> None:
        self._closed.set()
        if self._thread is not None:
            self._thread.join()

    def phases(self) -> tuple[Operators, Operators]:
        self.close()
        if self._failure is not None:
            raise ValueError(str(self._failure))
        start, audit, end = self.marks["etl"], self.marks["audit"], self.marks["end"]
        for _ in range(_SETTLE_ATTEMPTS):
            with self._lock:
                self._collect()
            if all(number in self._seen for number in range(start, end)):
                break
            time.sleep(_SETTLE_SECONDS)
        else:
            raise ValueError("some executions of this run never finished or are no longer retained")
        etl, checks = Operators(), Operators()
        for number, operators in self._seen.items():
            if start < number < audit:
                etl.add(operators)
            elif audit < number < end:
                checks.add(operators)
        return etl, checks

    def _follow(self) -> None:
        while not self._closed.wait(self._interval):
            try:
                with self._lock:
                    self._collect()
            except UNREADABLE as error:
                self._failure = error
                return

    def _listing(self) -> dict[int, str]:
        if not self._application:
            applications = self._fetch("")
            if len(applications) != 1:
                raise ValueError(f"expected one Spark application, found {len(applications)}")
            self._application = applications[0]["id"]
        listed: dict[int, str] = {}
        offset = 0
        path = f"/{self._application}/sql?details=false&planDescription=false&length={_PAGE}"
        while batch := self._fetch(f"{path}&offset={offset}"):
            listed.update((execution["id"], execution["status"]) for execution in batch)
            offset += len(batch)
        return listed

    def _read(self, number: int) -> dict[str, Any]:
        execution = self._fetch(f"/{self._application}/sql/{number}?details=true&planDescription=true")
        self._seen[number] = count_operators(execution)
        plan = execution.get("planDescription", "")
        for token, phase in self._expected.items():
            if token in plan:
                self.marks.setdefault(phase, number)
        return execution

    def _find_start(self, token: str) -> None:
        for number in sorted(self._listing(), reverse=True)[:_START_CANDIDATES]:
            if token in self._read(number).get("planDescription", ""):
                for earlier in [seen for seen in self._seen if seen < number]:
                    del self._seen[earlier]
                return
        self._seen.clear()

    def _collect(self) -> None:
        listed = self._listing()
        start = self.marks["etl"]
        for number, status in sorted(listed.items()):
            if number > start and status != "RUNNING" and number not in self._seen:
                self._read(number)
