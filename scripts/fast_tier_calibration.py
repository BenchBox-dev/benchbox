from __future__ import annotations

import argparse
import json
import multiprocessing
import os
import platform
import statistics
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from scripts.perf_smoke_baseline import normalize_cpu_model

SCHEMA = 1
CALIBRATION_ITERATIONS = 6_000_000
CALIBRATION_REPEATS = 3
_MASK = (1 << 64) - 1
PARALLEL_BARRIER_TIMEOUT_SECONDS = 120.0


HEAD_IDS_SCHEMA = 1
_deselected: set[str] = set()
_worker_payloads: dict[str, dict[str, list[str]]] = {}
_parallel_barrier: Any = None


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--collection-timing", type=Path, default=None)
    parser.addoption("--head-ids", type=Path, default=None)
    parser.addoption("--phases", type=Path, default=None)


def _is_xdist_controller(config: pytest.Config) -> bool:
    return bool(config.getoption("numprocesses", default=0)) and not hasattr(config, "workerinput")


@pytest.hookimpl(hookwrapper=True)
def pytest_collection(session: pytest.Session) -> Iterator[None]:
    from benchbox.utils.clock import elapsed_seconds, mono_time

    start = mono_time()
    yield
    output = session.config.getoption("collection_timing")
    if output is None or _is_xdist_controller(session.config):
        return
    worker = getattr(session.config, "workerinput", {}).get("workerid", "main")
    line = json.dumps({"process": worker, "seconds": elapsed_seconds(start)}) + "\n"
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("a", encoding="utf-8") as handle:
        handle.write(line)


def pytest_deselected(items: list[pytest.Item]) -> None:
    _deselected.update(item.nodeid for item in items)


def write_head_ids(path: Path, collected: set[str], deselected: set[str]) -> None:
    payload = {"schema": HEAD_IDS_SCHEMA, "collected": sorted(collected), "deselected": sorted(deselected - collected)}
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + f".{os.getpid()}.tmp")
    partial.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
    partial.replace(path)


@pytest.hookimpl(trylast=True)
def pytest_collection_finish(session: pytest.Session) -> None:
    config = session.config
    if config.getoption("head_ids") is None or session.testsfailed:
        return
    collected = {item.nodeid for item in session.items}
    if hasattr(config, "workerinput"):
        config.workeroutput["head_ids"] = {"collected": sorted(collected), "deselected": sorted(_deselected)}
    elif not _is_xdist_controller(config):
        write_head_ids(config.getoption("head_ids"), collected, _deselected)


def pytest_testnodedown(node: object, error: object) -> None:
    output = node.config.getoption("head_ids")
    payload = getattr(node, "workeroutput", {}).get("head_ids")
    if output is None or payload is None:
        return
    _worker_payloads[node.gateway.id] = payload
    collected = {nodeid for entry in _worker_payloads.values() for nodeid in entry["collected"]}
    deselected = {nodeid for entry in _worker_payloads.values() for nodeid in entry["deselected"]}
    write_head_ids(output, collected, deselected)


PHASES_SCHEMA = 1
_PHASE_INDEX = {"setup": 0, "call": 1, "teardown": 2}


class PhaseRecorder:
    def __init__(self, config: pytest.Config) -> None:
        from benchbox.utils.clock import elapsed_seconds, mono_time

        self._elapsed = elapsed_seconds
        self._now = mono_time
        self._config = config
        self._worker = getattr(config, "workerinput", {}).get("workerid", "main")
        self._tests: dict[str, list[float]] = {}
        self._fixtures: list[list[object]] = []
        self._nested: list[float] = []
        self._payloads: list[dict[str, object]] = []

    def _controller(self) -> bool:
        return _is_xdist_controller(self._config)

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        if self._controller():
            return
        phase = _PHASE_INDEX.get(report.when)
        if phase is None:
            return
        self._tests.setdefault(report.nodeid, [0.0, 0.0, 0.0])[phase] += report.duration

    @pytest.hookimpl(hookwrapper=True)
    def pytest_fixture_setup(self, fixturedef: object, request: object) -> Iterator[None]:
        scope = fixturedef.scope
        if scope == "function":
            yield
            return
        start = self._now()
        self._nested.append(0.0)
        yield
        inner = self._nested.pop()
        total = self._elapsed(start)
        seconds = max(0.0, total - inner)
        if self._nested:
            self._nested[-1] += total
        item = getattr(request, "_pyfuncitem", None)
        self._fixtures.append(
            [
                fixturedef.argname,
                _fixture_location(fixturedef, self._config.rootpath),
                scope,
                seconds,
                "" if item is None else item.nodeid,
            ]
        )

    def _payload(self) -> dict[str, object]:
        return {"worker": self._worker, "tests": self._tests, "fixtures": self._fixtures}

    def pytest_sessionfinish(self, session: pytest.Session) -> None:
        if self._controller():
            return
        if hasattr(self._config, "workerinput"):
            self._config.workeroutput["phases"] = self._payload()
        else:
            write_phases(self._config.getoption("phases"), [self._payload()])

    def pytest_testnodedown(self, node: object, error: object) -> None:
        payload = getattr(node, "workeroutput", {}).get("phases")
        if payload is not None:
            self._payloads.append(payload)

    @pytest.hookimpl(trylast=True)
    def pytest_unconfigure(self, config: pytest.Config) -> None:
        if self._controller() and self._payloads:
            write_phases(config.getoption("phases"), self._payloads)


def _fixture_location(fixturedef: object, root: Path) -> str:
    import inspect

    func = inspect.unwrap(fixturedef.func)
    try:
        source = inspect.getsourcefile(func)
        line = inspect.getsourcelines(func)[1]
    except (OSError, TypeError):
        source, line = None, 0
    if source is None:
        baseid = str(getattr(fixturedef, "baseid", "")).partition("::")[0]
        return f"{baseid}:0" if baseid else ""
    path = Path(source)
    try:
        path = path.relative_to(root)
    except ValueError:
        pass
    return f"{path.as_posix()}:{line}"


def write_phases(path: Path, payloads: list[dict[str, object]]) -> None:
    lines = [json.dumps({"kind": "header", "schema": PHASES_SCHEMA}, separators=(",", ":"))]
    for payload in payloads:
        worker = payload["worker"]
        for nodeid, (setup, call, teardown) in payload["tests"].items():
            record = {"kind": "test", "nodeid": nodeid, "setup": setup, "call": call, "teardown": teardown}
            lines.append(json.dumps({**record, "worker": worker}, separators=(",", ":")))
        for name, location, scope, seconds, test in payload["fixtures"]:
            record = {"kind": "fixture", "name": name, "location": location, "scope": scope, "seconds": seconds}
            lines.append(json.dumps({**record, "worker": worker, "test": test}, separators=(",", ":")))
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + f".{os.getpid()}.tmp")
    partial.write_text("\n".join(lines) + "\n", encoding="utf-8")
    partial.replace(path)


def pytest_configure(config: pytest.Config) -> None:
    if config.getoption("phases") is not None:
        config.pluginmanager.register(PhaseRecorder(config), "fast-tier-phase-recorder")


def run_workload(iterations: int) -> int:
    state = 0x9E3779B97F4A7C15
    for _ in range(iterations):
        state = (state * 6364136223846793005 + 1442695040888963407) & _MASK
        state ^= state >> 29
    return state


def measure_workload(iterations: int | None = None, repeats: int = CALIBRATION_REPEATS) -> dict[str, object]:
    from benchbox.utils.clock import elapsed_seconds, mono_time

    iterations = CALIBRATION_ITERATIONS if iterations is None else iterations
    runs: list[float] = []
    checksum = 0
    for _ in range(repeats):
        start = mono_time()
        checksum = run_workload(iterations)
        runs.append(elapsed_seconds(start))
    return {"iterations": iterations, "checksum": checksum, "run_seconds": runs, "best_seconds": min(runs)}


def _bind_barrier(barrier: Any) -> None:
    global _parallel_barrier
    _parallel_barrier = barrier


def _parallel_worker(iterations: int, repeats: int) -> list[float]:
    from benchbox.utils.clock import elapsed_seconds, mono_time

    runs: list[float] = []
    for _ in range(repeats):
        _parallel_barrier.wait(PARALLEL_BARRIER_TIMEOUT_SECONDS)
        start = mono_time()
        run_workload(iterations)
        runs.append(elapsed_seconds(start))
    return runs


def measure_parallel_workload(
    processes: int | None = None,
    iterations: int | None = None,
    repeats: int = CALIBRATION_REPEATS,
    context: Any = None,
) -> dict[str, Any]:
    processes = (os.cpu_count() or 1) if processes is None else processes
    iterations = CALIBRATION_ITERATIONS if iterations is None else iterations
    context = multiprocessing.get_context() if context is None else context
    barrier = context.Barrier(processes)
    with context.Pool(processes, initializer=_bind_barrier, initargs=(barrier,)) as pool:
        pending = [pool.apply_async(_parallel_worker, (iterations, repeats)) for _ in range(processes)]
        per_process = [task.get(PARALLEL_BARRIER_TIMEOUT_SECONDS * repeats) for task in pending]
    bests = [min(runs) for runs in per_process]
    return {
        "processes": processes,
        "iterations": iterations,
        "run_seconds": per_process,
        "best_seconds": min(bests),
        "median_seconds": statistics.median(bests),
    }


def read_collection_seconds(path: Path) -> list[float]:
    if not path.is_file():
        return []
    return [json.loads(line)["seconds"] for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def read_cpu_model(cpuinfo: Path = Path("/proc/cpuinfo")) -> str | None:
    raw: str | None = None
    if platform.system() == "Linux":
        try:
            for line in cpuinfo.read_text(encoding="utf-8", errors="replace").splitlines():
                key, _, value = line.partition(":")
                if key.strip().lower() == "model name" and value.strip():
                    raw = value
                    break
        except OSError:
            raw = None
    raw = raw or platform.processor() or None
    return normalize_cpu_model(raw) if raw else None


def build_record(collection_file: Path, run_id: str | None = None, run_attempt: str | None = None) -> dict[str, object]:
    collection = read_collection_seconds(collection_file)
    return {
        "schema": SCHEMA,
        "workload": measure_workload(),
        "collection": {
            "processes": len(collection),
            "max_seconds": max(collection) if collection else None,
            "seconds": collection,
        },
        "python": platform.python_version(),
        "cpu_count": os.cpu_count(),
        "cpu_model": read_cpu_model(),
        "measured_in": {"run_id": run_id, "run_attempt": run_attempt},
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Record runner speed calibration and pytest collection time.")
    parser.add_argument("--collection-file", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--run-attempt", default=None)
    parser.add_argument("--parallel-processes", type=int, default=None)
    args = parser.parse_args(argv)
    record = build_record(args.collection_file, args.run_id, args.run_attempt)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    try:
        record["parallel_probe"] = measure_parallel_workload(args.parallel_processes)
    except Exception as exc:
        print(f"Parallel calibration probe failed: {exc!r}")
    else:
        args.output.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
        parallel = record["parallel_probe"]
        print(
            f"Parallel probe best {parallel['best_seconds']:.3f}s median {parallel['median_seconds']:.3f}s "
            f"across {parallel['processes']} process(es)"
        )
    workload = record["workload"]
    collection = record["collection"]
    print(
        f"Runner calibration best {workload['best_seconds']:.3f}s over {workload['iterations']} iterations; "
        f"collection max {collection['max_seconds']} s across {collection['processes']} process(es)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
