from __future__ import annotations

import json
import re
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from http.client import HTTPConnection, HTTPException
from threading import Event, Lock, Thread, current_thread
from typing import Any
from urllib.parse import urlsplit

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
_MAX_READS = 100
_REQUEST_SECONDS = 5
_COLLECT_SECONDS = 15
_SETTLE_ATTEMPTS = 20
_SETTLE_SECONDS = 0.5
_START_CANDIDATES = 50
_MARKER_CANDIDATES = 3
UNREADABLE = (HTTPException, OSError, ValueError)

Fetch = Callable[[str], Any]


class CollectionDeadlineError(TimeoutError):
    pass


def http_fetch(base_url: str) -> Fetch:
    url = urlsplit(base_url)
    connection = HTTPConnection(url.netloc, timeout=_REQUEST_SECONDS)

    def get(path: str) -> Any:
        try:
            connection.request("GET", f"{url.path}/api/v1/applications{path}")
            response = connection.getresponse()
            body = response.read()
        except BaseException:
            connection.close()
            raise
        if response.status != 200:
            raise OSError(f"Spark UI answered {response.status} {response.reason}")
        return json.loads(body)

    def fetch(path: str) -> Any:
        try:
            return get(path)
        except (ConnectionError, HTTPException):
            return get(path)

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
    reads_text = False
    for node in execution.get("nodes", []):
        name = re.sub(r"^\^\s*|\s*\(\d+\)$", "", node["nodeName"]).strip()
        if _WRAPPER.match(name) or "_delta_log" in name:
            continue
        if metadata and name == "Scan parquet":
            continue
        reads_text |= "csv" in name.lower()
        counted.native_scans += bool(_NATIVE_SCAN.match(name))
        counted.spark_scans += bool(_SPARK_SCAN.match(name))
        if _NATIVE.search(name):
            counted.native += 1
        else:
            counted.other[name] += 1
    if metadata and not (reads_text or counted.native_scans or counted.spark_scans):
        return Operators()
    return counted


class ExecutionLog:
    def __init__(self, fetch: Fetch, interval: float = 5.0) -> None:
        self._fetch = fetch
        self._interval = interval
        self._lock = Lock()
        self._collecting = Lock()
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
        with self._lock:
            phase = self._expected[token]
        if not self._settle(lambda: self._reached(phase), token):
            raise ValueError("it does not list this run's statements, so it may belong to another server")
        if self._thread is None:
            self._thread = Thread(target=self._follow, daemon=True)
            self._thread.start()

    def close(self) -> None:
        self._closed.set()
        if self._thread is not None:
            self._thread.join(timeout=_REQUEST_SECONDS + 1)
            if self._thread.is_alive():
                with self._lock:
                    self._failure = TimeoutError("Spark UI collection did not stop")

    def phases(self) -> tuple[Operators, Operators]:
        self.close()
        with self._lock:
            if self._failure is not None:
                raise ValueError(str(self._failure))
            if not {"etl", "audit", "end"} <= self.marks.keys():
                raise ValueError("the run did not reach the audit")
            end = self.marks["end"]
        if not self._settle(lambda: self._through == end):
            raise ValueError("some executions of this run never finished or are no longer retained")
        return self._etl, self._audit

    def _reached(self, phase: str) -> bool:
        with self._lock:
            if self._failure is not None:
                raise ValueError(str(self._failure))
            return phase in self.marks

    def _settle(self, done: Callable[[], bool], token: str | None = None) -> bool:
        idle = 0
        while not done():
            if idle == _SETTLE_ATTEMPTS:
                return False
            if not self._tick(token) and not done():
                idle += 1
                time.sleep(_SETTLE_SECONDS)
        return True

    def _tick(self, token: str | None = None) -> bool:
        with self._collecting:
            before = self._through, len(self._pending)
            try:
                return self._collect(mono_time() + _COLLECT_SECONDS, token)
            except CollectionDeadlineError:
                if (self._through, len(self._pending)) == before:
                    raise
                return True

    def _follow(self) -> None:
        delay = self._interval
        while not self._closed.wait(delay):
            delay = self._interval
            try:
                if self._tick():
                    delay = 0
            except CollectionDeadlineError:
                continue
            except UNREADABLE as error:
                if not self._closed.is_set():
                    with self._lock:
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

    def _read(self, number: int, deadline: float) -> dict[str, Any] | None:
        path = f"/{self._application}/sql/{number}?details=true&planDescription=true"
        execution = self._request(path, deadline)
        if execution["id"] != number or execution["status"] == "FAILED":
            raise ValueError(f"Spark UI execution {number} is not a completed statement")
        return execution if execution["status"] == "COMPLETED" else None

    def _mark(self, phase: str, number: int) -> None:
        with self._lock:
            self.marks.setdefault(phase, number)

    def _marked(self, phase: str) -> int | None:
        with self._lock:
            return self.marks.get(phase)

    def _find_marker(self, token: str, listed: dict[int, tuple[str, int]], deadline: float) -> None:
        with self._lock:
            phase = self._expected[token]
            if phase in self.marks:
                return
        candidates = _START_CANDIDATES if phase == "etl" else _MARKER_CANDIDATES
        for number in sorted(listed, reverse=True)[:candidates]:
            if number <= self._through or number in self._pending or listed[number][0] != "COMPLETED":
                continue
            execution = self._read(number, deadline)
            if execution is not None and token in execution.get("planDescription", ""):
                self._mark(phase, number)
                if phase == "etl":
                    self._through = number
                else:
                    self._pending[number] = Operators()
                return

    def _collect(self, deadline: float, token: str | None) -> bool:
        listed = self._listing(deadline)
        if token is not None:
            self._find_marker(token, listed, deadline)
        if self._marked("etl") is None:
            return False
        earlier, self._durations = self._durations, {number: duration for number, (_, duration) in listed.items()}
        reads = 0
        for number, (status, duration) in sorted(listed.items()):
            if number <= self._through or number in self._pending:
                continue
            if status == "RUNNING" or earlier.get(number) != duration:
                continue
            end = self._marked("end")
            if end is not None and number > end:
                break
            if status == "FAILED":
                raise ValueError(f"Spark UI execution {number} failed")
            if number - self._through > _MAX_PENDING:
                raise ValueError("Spark UI execution gap exceeds the retained window")
            if reads == _MAX_READS:
                return True
            if (execution := self._read(number, deadline)) is None:
                continue
            reads += 1
            plan = execution.get("planDescription", "")
            with self._lock:
                phase = next((phase for token, phase in self._expected.items() if token in plan), None)
            if phase is not None:
                self._mark(phase, number)
            self._pending[number] = count_operators(execution) if phase is None else Operators()
            self._fold()
        self._fold()
        return False

    def _fold(self) -> None:
        audit = self._marked("audit")
        while self._through + 1 in self._pending:
            self._through += 1
            operators = self._pending.pop(self._through)
            (self._audit if audit is not None and self._through > audit else self._etl).add(operators)
