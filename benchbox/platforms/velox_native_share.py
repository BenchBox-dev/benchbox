from __future__ import annotations

import json
import re
import time
import urllib.request
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from http.client import HTTPException
from threading import Event, Lock, Thread, current_thread
from typing import Any

from benchbox.utils.clock import mono_time

_NATIVE = re.compile(r"Transformer\b|^(Velox)?Columnar")
_WRAPPER = re.compile(
    r"^(WholeStageCodegen|WholeStageCodegenTransformer|InputIteratorTransformer|InputAdapter|AdaptiveSparkPlan|"
    r"AQEShuffleRead|ReusedExchange|ReusedSubquery|Subquery|SubqueryBroadcast|ColumnarSubqueryBroadcast|"
    r"ColumnarToRow|RowToColumnar|VeloxColumnarToRow|RowToVeloxColumnar|VeloxResizeBatches|VeloxAppendBatches|"
    r"ShuffleQueryStage|BroadcastQueryStage|ResultQueryStage|TableCacheQueryStage|CommandResult|Execute .*)$"
)
_NATIVE_SCAN = re.compile(r"^DeltaScanTransformer\b")
_SPARK_SCAN = re.compile(r"^Scan parquet\b")
_PAGE = 200
_MAX_PENDING = 1000
_REQUEST_SECONDS = 5
_COLLECT_SECONDS = 15
_SETTLE_ATTEMPTS = 20
_SETTLE_SECONDS = 0.5
_START_CANDIDATES = 50
UNREADABLE = (HTTPException, OSError, ValueError)

Fetch = Callable[[str], Any]


class CollectionDeadlineError(TimeoutError):
    pass


def http_fetch(base_url: str) -> Fetch:
    def fetch(path: str) -> Any:
        with urllib.request.urlopen(f"{base_url}/api/v1/applications{path}", timeout=_REQUEST_SECONDS) as response:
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


def count_operators(execution: dict[str, Any]) -> Operators:
    counted = Operators()
    metadata = "_delta_log" in execution.get("planDescription", "")
    for node in execution.get("nodes", []):
        name = re.sub(r"^\^\s*|\s*\(\d+\)$", "", node["nodeName"]).strip()
        if _WRAPPER.match(name) or "_delta_log" in name:
            continue
        if metadata and name == "Scan parquet":
            continue
        counted.native_scans += bool(_NATIVE_SCAN.match(name))
        counted.spark_scans += bool(_SPARK_SCAN.match(name))
        if _NATIVE.search(name):
            counted.native += 1
        else:
            counted.other[name] += 1
    if metadata and not (counted.native_scans or counted.spark_scans):
        return Operators()
    return counted


class ExecutionLog:
    def __init__(self, fetch: Fetch, interval: float = 5.0) -> None:
        self._fetch = fetch
        self._interval = interval
        self._lock = Lock()
        self._closed = Event()
        self._thread: Thread | None = None
        self._expected: dict[str, str] = {}
        self._etl = Operators()
        self._audit = Operators()
        self._pending: dict[int, Operators] = {}
        self._durations: dict[int, int] = {}
        self._through = -1
        self._offset = 0
        self._application = ""
        self._failure: Exception | None = None
        self.marks: dict[str, int] = {}

    def expect(self, token: str, phase: str) -> None:
        with self._lock:
            self._expected[token] = phase

    def confirm(self, token: str) -> None:
        phase = self._expected[token]
        deadline: float | None = None
        for _ in range(_SETTLE_ATTEMPTS):
            with self._lock:
                deadline = mono_time() + _COLLECT_SECONDS if deadline is None else deadline
                if self._failure is not None:
                    raise ValueError(str(self._failure))
                if not self.marks:
                    self._find_start(token, deadline)
                else:
                    self._collect(deadline)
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
            self._thread.join(timeout=_REQUEST_SECONDS + 1)
            if self._thread.is_alive():
                self._failure = TimeoutError("Spark UI collection did not stop")

    def phases(self) -> tuple[Operators, Operators]:
        self.close()
        if self._failure is not None:
            raise ValueError(str(self._failure))
        if not {"etl", "audit", "end"} <= self.marks.keys():
            raise ValueError("the run did not reach the audit")
        deadline = mono_time() + _COLLECT_SECONDS
        for _ in range(_SETTLE_ATTEMPTS):
            if self._through == self.marks["end"]:
                return self._etl, self._audit
            time.sleep(_SETTLE_SECONDS)
            self._collect(deadline)
        raise ValueError("some executions of this run never finished or are no longer retained")

    def _follow(self) -> None:
        while not self._closed.wait(self._interval):
            try:
                with self._lock:
                    self._collect(mono_time() + _COLLECT_SECONDS)
            except CollectionDeadlineError:
                continue
            except UNREADABLE as error:
                if not self._closed.is_set():
                    self._failure = error
                return

    def _request(self, path: str, deadline: float) -> Any:
        if mono_time() >= deadline:
            raise CollectionDeadlineError("Spark UI collection exceeded its deadline")
        if self._closed.is_set() and current_thread() is self._thread:
            raise ValueError("Spark UI collection stopped")
        return self._fetch(path)

    def _listing(self, deadline: float) -> dict[int, tuple[str, int]]:
        if not self._application:
            applications = self._request("", deadline)
            if len(applications) != 1:
                raise ValueError(f"expected one Spark application, found {len(applications)}")
            self._application = applications[0]["id"]
        listed: dict[int, tuple[str, int]] = {}
        first = offset = max(0, self._offset - _PAGE)
        path = f"/{self._application}/sql?details=false&planDescription=false&length={_PAGE}"
        while True:
            batch = self._request(f"{path}&offset={offset}", deadline)
            listed.update((execution["id"], (execution["status"], execution["duration"])) for execution in batch)
            if len(listed) > _MAX_PENDING + _PAGE:
                raise ValueError("Spark UI listing exceeds the retained window")
            offset += len(batch)
            if len(batch) < _PAGE:
                break
        if first and min(listed, default=0) > self._through + 1:
            self._offset = 0
            return self._listing(deadline)
        self._offset = max(0, offset - sum(number > self._through for number in listed))
        return listed

    def _read(self, number: int, deadline: float) -> dict[str, Any]:
        path = f"/{self._application}/sql/{number}?details=true&planDescription=true"
        execution = self._request(path, deadline)
        if execution["id"] != number or execution["status"] != "COMPLETED":
            raise ValueError(f"Spark UI execution {number} is not a completed statement")
        return execution

    def _find_start(self, token: str, deadline: float) -> None:
        listed = self._listing(deadline)
        for number in sorted(listed, reverse=True)[:_START_CANDIDATES]:
            if listed[number][0] != "COMPLETED":
                continue
            if token in self._read(number, deadline).get("planDescription", ""):
                self.marks["etl"] = self._through = number
                return

    def _collect(self, deadline: float) -> None:
        listed = self._listing(deadline)
        earlier, self._durations = self._durations, {number: duration for number, (_, duration) in listed.items()}
        for number, (status, duration) in sorted(listed.items()):
            if number <= self._through or number in self._pending:
                continue
            if status == "RUNNING" or earlier.get(number) != duration:
                continue
            if "end" in self.marks and number > self.marks["end"]:
                break
            if status == "FAILED":
                raise ValueError(f"Spark UI execution {number} failed")
            if number - self._through > _MAX_PENDING:
                raise ValueError("Spark UI execution gap exceeds the retained window")
            execution = self._read(number, deadline)
            for token, phase in self._expected.items():
                if token in execution.get("planDescription", ""):
                    self.marks.setdefault(phase, number)
                    break
            self._pending[number] = count_operators(execution)
            while self._through + 1 in self._pending:
                self._through += 1
                operators = self._pending.pop(self._through)
                if self._through not in self.marks.values():
                    auditing = "audit" in self.marks and self._through > self.marks["audit"]
                    (self._audit if auditing else self._etl).add(operators)
