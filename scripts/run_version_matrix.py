#!/usr/bin/env python3

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from importlib import metadata
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import psutil

from benchbox.utils.clock import elapsed_seconds, mono_time
from benchbox.utils.process_tree import tree_footprint_bytes
from benchbox.utils.resource_limits import (
    AdmissionResult,
    HostPressure,
    admit_heavy_work,
    evaluate_admission,
    heavy_memory_budget_gib,
    read_host_pressure,
)
from scripts.version_matrix_specs import (
    GIB,
    SPECS,
    Cell,
    MatrixSpec,
    query_revisions,
    round_order,
    scale_argument,
    scale_token,
)

RUNTIME_DISTRIBUTIONS = ("polars-runtime-32", "polars-runtime-64", "polars-runtime-compat")
OOM_EXIT_CODES = (-9, 137)
TIMEOUT_EXIT_CODE = 124
OUTSIDE_KILL_MARGIN_S = 60
CRITICAL_PRESSURE = 4
CRITICAL_SAMPLES = 3
REGENERABLE_SUBDIRS = ("datagen", "databases")
WATCHDOG_HEADROOM_GIB = 1.0
MANIFEST_NAME = "matrix-manifest.json"
OUTSIDE_STOP_ATTEMPTS = 2

CLI_DESCRIPTION = (
    "Run a reproducible engine version matrix.\n"
    "\n"
    "The matrix is operator-run: it generates each benchmark dataset once, then\n"
    "loads and measures it with every package version in the selected engine spec.\n"
    "Each power cell is a separate BenchBox invocation, repeated per the spec.\n"
    "Results stay outside the checkout and are recorded in ``matrix-manifest.json``;\n"
    "analyze them with ``scripts/analyze_version_matrix.py``. Generated data and\n"
    "databases are removed when the matrix ends unless ``--keep-data`` is given;\n"
    "a setup matrix that fails keeps them so that ``--resume`` can continue it.\n"
    "The log, records, qualification and manifest always stay.\n"
    "``pins.datagen_manifests`` records the SHA-256 of each\n"
    "``_datagen_manifest.json``. A manifest carries its creation time, so data\n"
    "generated again never matches these pins: pass ``--keep-data`` when a\n"
    "follow-up needs the same files.\n"
    "\n"
    "Run from the BenchBox checkout with ``uv run --no-sync`` because the runner\n"
    "changes the installed engine package between subprocesses while the project\n"
    "lock stays unchanged.\n"
)


@dataclass(frozen=True)
class Step:
    kind: str
    benchmark: str | None = None
    scale: float | None = None
    version: str | None = None
    repetition: int | None = None


def plan_steps(spec: MatrixSpec) -> list[Step]:
    steps = [Step("generate", benchmark, scale) for benchmark, scale in spec.benchmarks]
    for version in spec.versions:
        steps.append(Step("install", version=version))
        for benchmark, scale in spec.benchmarks:
            steps.append(Step("load", benchmark, scale, version))
            steps.extend(
                Step("power", benchmark, scale, version, repetition) for repetition in range(1, spec.repetitions + 1)
            )
    return steps


def _command_text(command: list[str]) -> str:
    return shlex.join(command)


def _append_log(log_path: Path, text: str) -> None:
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(text)
        if not text.endswith("\n"):
            handle.write("\n")


def _run_command(
    command: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    log_path: Path,
    dry_run: bool,
) -> tuple[int, str, float]:
    if dry_run:
        print(f"$ {_command_text(command)}")
        return 0, "", 0.0

    _append_log(log_path, f"$ {_command_text(command)}\n")
    started = mono_time()
    completed = subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True, check=False)
    elapsed = elapsed_seconds(started)
    output = (completed.stdout or "") + (completed.stderr or "")
    _append_log(log_path, output)
    _append_log(log_path, f"[exit={completed.returncode} elapsed_s={elapsed:.3f}]\n")
    return completed.returncode, output, elapsed


def _find_result_path(output: str, *, cwd: Path) -> Path:
    for line in reversed(output.splitlines()):
        candidate = Path(line.strip())
        if not candidate.is_absolute():
            candidate = cwd / candidate
        if candidate.is_file() and candidate.suffix == ".json":
            return candidate.resolve()
    raise RuntimeError("BenchBox completed without emitting an existing result JSON path")


def install_command(spec: MatrixSpec, version: str) -> list[str]:
    return [
        "uv",
        "pip",
        "install",
        "--prerelease=allow",
        "--python",
        sys.executable,
        f"{spec.driver_package}=={version}",
    ]


def _clear_databases(spec: MatrixSpec, output_dir: Path, benchmark: str, scale: float) -> None:
    database_dir = output_dir / "databases" / f"{benchmark}_sf{scale_token(scale)}"
    if not database_dir.exists():
        return
    for suffix in spec.cleared_database_suffixes:
        for path in database_dir.glob(f"*{suffix}"):
            if path.is_file() or path.is_symlink():
                path.unlink()


def remove_regenerable_data(output_dir: Path) -> None:
    for name in REGENERABLE_SUBDIRS:
        path = output_dir / name
        if path.exists():
            shutil.rmtree(path)


def benchbox_command(
    spec: MatrixSpec,
    *,
    phase: str,
    benchmark: str,
    scale: float,
    version: str | None = None,
) -> list[str]:
    command = [
        "uv",
        "run",
        "--no-sync",
        "--",
        "benchbox",
        "run",
        "--non-interactive",
        "--quiet",
        "--compression",
        spec.compression,
        "--phases",
        phase,
        "--benchmark",
        benchmark,
        "--scale",
        scale_argument(scale),
    ]
    if phase != "generate":
        command[7:7] = ["--platform", spec.platform]
    command.extend(spec.driver_platform_options(version))
    return command


def _load_payload(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"Result bundle is not an object: {path}")
    return payload


def _record(
    *,
    output_dir: Path,
    result_path: Path,
    phase: str,
    benchmark: str,
    scale: float,
    requested_version: str | None,
    repetition: int | None,
    elapsed_s: float,
) -> dict[str, Any]:
    payload = _load_payload(result_path)
    platform = payload.get("platform") if isinstance(payload.get("platform"), dict) else {}
    execution = payload.get("execution") if isinstance(payload.get("execution"), dict) else {}
    summary = payload.get("summary") if isinstance(payload.get("summary"), dict) else {}
    queries = summary.get("queries") if isinstance(summary.get("queries"), dict) else {}
    return {
        "path": result_path.relative_to(output_dir).as_posix(),
        "phase": phase,
        "benchmark": benchmark,
        "scale": scale,
        "requested_version": requested_version,
        "repetition": repetition,
        "elapsed_s": round(elapsed_s, 3),
        "platform_version": (
            execution.get("driver_version_resolved")
            or execution.get("driver_resolved_version")
            or platform.get("client_version")
            or platform.get("version")
        ),
        "client_version": platform.get("client_version"),
        "driver_resolved_version": execution.get("driver_version_resolved") or execution.get("driver_resolved_version"),
        "driver_actual_version": execution.get("driver_version_actual") or execution.get("driver_actual_version"),
        "validation": summary.get("validation"),
        "query_total": queries.get("total"),
        "query_failed": queries.get("failed"),
    }


def _write_json(path: Path, payload: Any) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(path)


def parse_freeze(text: str) -> dict[str, str]:
    packages: dict[str, str] = {}
    for line in text.splitlines():
        name, separator, version = line.strip().partition("==")
        if separator:
            packages[name.lower().replace("_", "-")] = version
    return packages


def verify_installation(packages: dict[str, str], version: str) -> dict[str, Any]:
    if packages.get("polars") != version:
        raise RuntimeError(f"expected polars=={version}, found {packages.get('polars')}")
    runtimes = {name: value for name, value in packages.items() if name.startswith("polars-runtime-")}
    stale = {name: value for name, value in runtimes.items() if value != version}
    if stale:
        raise RuntimeError(f"stale Polars runtime distributions for {version}: {stale}")
    return {"polars": version, "runtimes": runtimes, "pyarrow": packages.get("pyarrow")}


def check_pins(expected: dict[str, Any], current: dict[str, Any]) -> None:
    changed = sorted(key for key in expected if expected[key] != current.get(key))
    if changed:
        raise RuntimeError(f"pinned value changed mid-matrix: {', '.join(changed)}")


def classify_outcome(
    spec: MatrixSpec,
    *,
    exit_code: int,
    timed_out: bool,
    safety_abort: bool,
    result_ok: bool,
    peak_rss_gib: float,
    swap_growth_gib: float,
) -> str:
    if safety_abort:
        return "resource-policy-exceeded"
    if timed_out or exit_code == TIMEOUT_EXIT_CODE:
        return "timeout"
    if exit_code in OOM_EXIT_CODES:
        return "oom-killed"
    if exit_code != 0 or not result_ok:
        return "execution-failure"
    if peak_rss_gib > spec.rss_limit_gib or swap_growth_gib > spec.swap_limit_gib:
        return "resource-policy-exceeded"
    return "completed"


def generate_command(platform: str, benchmark: str, scale: float) -> list[str]:
    return [
        "uv",
        "run",
        "--no-sync",
        "--",
        "benchbox",
        "run",
        "--non-interactive",
        "--quiet",
        "--platform",
        platform,
        "--phases",
        "generate",
        "--benchmark",
        benchmark,
        "--scale",
        scale_argument(scale),
    ]


def cell_options(spec: MatrixSpec, benchmark: str, scale: float, engine: str) -> list[str]:
    return [
        "--platform",
        spec.platform,
        "--benchmark",
        benchmark,
        "--scale",
        scale_argument(scale),
        "--tuning",
        "notuning",
        "--ignore-memory-warnings",
        "--platform-option",
        "rechunk=false",
        "--execution-engine",
        engine,
    ]


def prime_command(spec: MatrixSpec, benchmark: str, scale: float) -> list[str]:
    base = ["uv", "run", "--no-sync", "--", "benchbox", "run", "--non-interactive", "--quiet", "--phases", "load"]
    return [*base, *cell_options(spec, benchmark, scale, "default")]


def outside_kill_after_s(spec: MatrixSpec) -> float | None:
    return None if spec.cell_timeout_s is None else spec.cell_timeout_s + OUTSIDE_KILL_MARGIN_S


def cell_command(spec: MatrixSpec, cell: Cell) -> list[str]:
    base = [
        "uv",
        "run",
        "--no-sync",
        "--",
        "benchbox",
        "run",
        "--non-interactive",
        "--quiet",
        "--iterations",
        str(spec.iterations),
    ]
    if spec.cell_timeout_s is not None:
        base += ["--timeout", str(int(spec.cell_timeout_s))]
    return [*base, *cell_options(spec, cell.benchmark, spec.scales[cell.benchmark], cell.engine)]


def plan_lines(spec: MatrixSpec, *, shuffle_seed: int, first_round: int, rounds: int) -> list[str]:
    lines = [
        f"# {rounds} rounds x {len(spec.cells())} cells = {rounds * len(spec.cells())} invocations "
        f"(shuffle seed {shuffle_seed}, first round {first_round})"
    ]
    lines.extend(f"$ {shlex.join(generate_command(spec.platform, name, scale))}" for name, scale in spec.benchmarks)
    lines.extend(f"$ {shlex.join(prime_command(spec, name, scale))}" for name, scale in spec.benchmarks)
    for round_index in range(first_round, first_round + rounds):
        order = round_order(spec, shuffle_seed, round_index)
        for position, cell in enumerate(order, start=1):
            lines.append(
                f"round {round_index} position {position}/{len(order)} {cell.cell_id}: install polars=={cell.version}; "
                f"$ {shlex.join(cell_command(spec, cell))}"
            )
    return lines


def run_matrix(spec: MatrixSpec, *, output_dir: Path, repo_root: Path, dry_run: bool) -> dict[str, Any]:
    if output_dir == repo_root or repo_root in output_dir.parents:
        raise ValueError(f"output directory must be outside the checkout: {output_dir}")
    if not dry_run:
        if output_dir.exists() and any(output_dir.iterdir()):
            raise ValueError(f"output directory must be new or empty: {output_dir}")
        output_dir.mkdir(parents=True, exist_ok=True)
    log_path = output_dir / "matrix.log"
    env = os.environ.copy()
    env["BENCHBOX_OUTPUT_DIR"] = str(output_dir)
    env["PYTHONUNBUFFERED"] = "1"
    records: list[dict[str, Any]] = []

    for step in plan_steps(spec):
        if step.kind == "install":
            assert step.version is not None
            status, output, _ = _run_command(
                install_command(spec, step.version), cwd=repo_root, env=env, log_path=log_path, dry_run=dry_run
            )
            if status:
                raise RuntimeError(
                    f"Could not install {spec.display_name} {step.version}; see {log_path}\n{output[-2000:]}"
                )
            continue
        assert step.benchmark is not None and step.scale is not None
        if step.kind == "load" and not dry_run:
            _clear_databases(spec, output_dir, step.benchmark, step.scale)
        command = benchbox_command(
            spec, phase=step.kind, benchmark=step.benchmark, scale=step.scale, version=step.version
        )
        status, output, elapsed_s = _run_command(command, cwd=repo_root, env=env, log_path=log_path, dry_run=dry_run)
        if status:
            raise RuntimeError(
                f"BenchBox {step.kind} failed for {step.benchmark} v{step.version or '-'}; see {log_path}"
            )
        if dry_run:
            continue
        records.append(
            _record(
                output_dir=output_dir,
                result_path=_find_result_path(output, cwd=repo_root),
                phase=step.kind,
                benchmark=step.benchmark,
                scale=step.scale,
                requested_version=step.version,
                repetition=step.repetition,
                elapsed_s=elapsed_s,
            )
        )
        with (output_dir / "matrix-records.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(records[-1], sort_keys=True) + "\n")

    manifest = {
        "schema_version": "1",
        "created_at": datetime.now(tz=timezone.utc).isoformat(),
        "versions": list(spec.versions),
        "benchmarks": [{"id": name, "scale": scale} for name, scale in spec.benchmarks],
        "repetitions": spec.repetitions,
        "compression": spec.compression,
        "expected_runs": spec.expected_benchmark_runs,
        "records": records,
    }
    if not dry_run:
        _write_json(output_dir / MANIFEST_NAME, manifest)
        manifest["pins"] = current_pins(repo_root, output_dir / "datagen", spec)
        _write_json(output_dir / MANIFEST_NAME, manifest)
    return manifest


def _run_logged(command: list[str], *, cwd: Path, env: dict[str, str], log_path: Path) -> tuple[int, str, float]:
    _append_log(log_path, f"$ {shlex.join(command)}\n")
    started = mono_time()
    completed = subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True, check=False)
    elapsed = elapsed_seconds(started)
    output = (completed.stdout or "") + (completed.stderr or "")
    _append_log(log_path, output)
    _append_log(log_path, f"[exit={completed.returncode} elapsed_s={elapsed:.3f}]\n")
    return completed.returncode, completed.stdout or "", elapsed


def _find_optional_result_path(output: str, *, cwd: Path) -> Path | None:
    for line in reversed(output.splitlines()):
        candidate = Path(line.strip())
        if not candidate.is_absolute():
            candidate = cwd / candidate
        if candidate.is_file() and candidate.suffix == ".json":
            return candidate.resolve()
    return None


def swap_out_bytes() -> int:
    page = os.sysconf("SC_PAGE_SIZE")
    text = subprocess.run(["vm_stat"], capture_output=True, text=True, check=False).stdout
    for line in text.splitlines():
        if line.startswith("Swapouts"):
            return int(line.split(":")[1].strip().rstrip(".")) * page
    return 0


def pressure_level() -> int:
    text = subprocess.run(
        ["sysctl", "-n", "kern.memorystatus_vm_pressure_level"], capture_output=True, text=True, check=False
    ).stdout.strip()
    return int(text) if text else 1


def directory_bytes(path: Path) -> int:
    total = 0
    for item in path.rglob("*"):
        try:
            if item.is_file():
                total += item.stat().st_size
        except OSError:
            continue
    return total


POLARS_TEMP_SUBDIR = "polars-temp"
PROCESS_TEMP_SUBDIR = "tmp"


def spill_bytes(cell_temp_dir: Path) -> int:
    out_of_core = sum(directory_bytes(path) for path in (cell_temp_dir / PROCESS_TEMP_SUBDIR).glob("polars-*/spill"))
    return directory_bytes(cell_temp_dir / POLARS_TEMP_SUBDIR) + out_of_core


def host_state(path: Path) -> dict[str, Any]:
    load = os.getloadavg()
    return {
        "load_1m": round(load[0], 2),
        "pressure_level": pressure_level(),
        "free_disk_gib": round(shutil.disk_usage(path).free / GIB, 1),
        "swap_out_bytes": swap_out_bytes(),
    }


def host_description() -> dict[str, Any]:
    return {
        "platform": platform.platform(),
        "machine": platform.machine(),
        "cpu_count": os.cpu_count(),
        "memory_gib": round(psutil.virtual_memory().total / GIB, 1),
        "python": platform.python_version(),
    }


def _kill_group(process: subprocess.Popen[str]) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def cell_memory_limit_bytes() -> int | None:
    budget = heavy_memory_budget_gib()
    if budget is None or budget <= WATCHDOG_HEADROOM_GIB:
        return None
    return int((budget - WATCHDOG_HEADROOM_GIB) * GIB)


def monitor(
    spec: MatrixSpec,
    process: subprocess.Popen[str],
    spill_dir: Path,
    swap_start: int,
    pressure_start: int,
    memory_limit_bytes: int | None = None,
) -> dict[str, Any]:
    root = psutil.Process(process.pid)
    started = mono_time()
    peak_rss = 0
    peak_footprint = 0
    peak_spill = 0
    max_pressure = pressure_start
    critical = 0
    samples = 0
    timed_out = False
    safety_abort = False
    memory_limit_abort = False
    while process.poll() is None:
        try:
            total = 0
            for member in [root, *root.children(recursive=True)]:
                try:
                    total += member.memory_info().rss
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
            peak_rss = max(peak_rss, total)
        except psutil.NoSuchProcess:
            pass
        footprint = tree_footprint_bytes(process.pid) or 0
        peak_footprint = max(peak_footprint, footprint)
        if memory_limit_bytes is not None and footprint > memory_limit_bytes:
            memory_limit_abort = True
            _kill_group(process)
            break
        peak_spill = max(peak_spill, spill_bytes(spill_dir))
        if samples % 5 == 0:
            level = pressure_level()
            max_pressure = max(max_pressure, level)
            critical = critical + 1 if level >= CRITICAL_PRESSURE else 0
            if critical >= CRITICAL_SAMPLES or swap_out_bytes() - swap_start > spec.safety_swap_gib * GIB:
                safety_abort = True
                _kill_group(process)
                break
        samples += 1
        if (limit := outside_kill_after_s(spec)) is not None and elapsed_seconds(started) > limit:
            timed_out = True
            _kill_group(process)
            break
        time.sleep(1)
    process.wait()
    return {
        "peak_rss_bytes": peak_rss,
        "peak_footprint_bytes": peak_footprint,
        "peak_spill_bytes": max(peak_spill, spill_bytes(spill_dir)),
        "max_pressure": max_pressure,
        "timed_out": timed_out,
        "safety_abort": safety_abort,
        "memory_limit_abort": memory_limit_abort,
    }


def extract_result(payload: dict[str, Any], spec: MatrixSpec, cell: Cell) -> dict[str, Any]:
    platform_info = payload.get("platform") if isinstance(payload.get("platform"), dict) else {}
    config = platform_info.get("config") if isinstance(platform_info.get("config"), dict) else {}
    summary = payload.get("summary") if isinstance(payload.get("summary"), dict) else {}
    counts = summary.get("queries") if isinstance(summary.get("queries"), dict) else {}
    measured = [
        query
        for query in payload.get("queries", [])
        if isinstance(query, dict) and query.get("run_type") == "measurement"
    ]
    rows_by_iteration = Counter(query.get("iter", 1) for query in measured)
    distinct_by_iteration = Counter(
        iteration
        for iteration, _, _ in {(query.get("iter", 1), query.get("stream"), query.get("id")) for query in measured}
    )
    iterations = sorted(rows_by_iteration)
    queries = {
        f"{query.get('stream')}:{query.get('id')}": {
            "rows": query.get("rows"),
            "status": query.get("status"),
            "ms": query.get("ms"),
        }
        for query in measured
        if query.get("iter", 1) == iterations[-1]
    }
    receipt = platform_info.get("execution_engine")
    if not isinstance(receipt, dict):
        receipt = config.get("execution_engine") if isinstance(config.get("execution_engine"), dict) else {}
    requested = receipt.get("requested", config.get("engine_requested"))
    expected = spec.query_counts[cell.benchmark]
    expected_iterations = spec.iterations or 1
    checks = {
        "rechunk_effective_false": config.get("rechunk_effective") is False,
        "engine_matches": requested == cell.engine,
        "polars_version_matches": platform_info.get("version") == cell.version,
        "iteration_count_matches": len(iterations) == expected_iterations,
        "query_count_matches": counts.get("total") == expected * expected_iterations
        and len(queries) == expected
        and all(rows_by_iteration[i] == distinct_by_iteration[i] == expected for i in iterations),
        "no_failed_queries": counts.get("failed") == 0,
    }
    return {
        "validation": summary.get("validation"),
        "query_revisions": query_revisions(payload),
        "measured_iterations": len(iterations),
        "query_total": counts.get("total"),
        "query_failed": counts.get("failed"),
        "rechunk_effective": config.get("rechunk_effective"),
        "execution_engine": receipt,
        "engine_requested": requested,
        "collect_engine_argument": (receipt.get("applied_native") or {})
        .get("collect_kwargs", {})
        .get("engine", config.get("collect_engine_argument")),
        "polars_version": platform_info.get("version"),
        "polars_runtime_package": config.get("polars_runtime_package"),
        "polars_runtime_version": config.get("polars_runtime_version"),
        "queries": queries,
        "checks": checks,
        "result_ok": all(checks.values()),
    }


def _git(repo_root: Path, *arguments: str) -> str:
    return subprocess.run(["git", *arguments], cwd=repo_root, capture_output=True, text=True, check=True).stdout.strip()


def current_pins(repo_root: Path, datagen_root: Path, spec: MatrixSpec) -> dict[str, Any]:
    manifests = {}
    for name, _ in spec.benchmarks:
        for path in sorted(datagen_root.glob(f"{name}_sf*/_datagen_manifest.json")):
            manifests[path.parent.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return {
        "benchbox_commit": _git(repo_root, "rev-parse", "HEAD"),
        "pyarrow": metadata.version("pyarrow"),
        "thread_count": spec.thread_count,
        "datagen_manifests": manifests,
    }


def prepare_cell_environment(
    cell: Cell, spec: MatrixSpec, *, repo_root: Path, env: dict[str, str], log_path: Path
) -> dict[str, Any]:
    _run_logged(
        ["uv", "pip", "uninstall", "--python", sys.executable, "polars", *RUNTIME_DISTRIBUTIONS],
        cwd=repo_root,
        env=env,
        log_path=log_path,
    )
    status, _, _ = _run_logged(
        ["uv", "pip", "install", "--python", sys.executable, f"polars=={cell.version}"],
        cwd=repo_root,
        env=env,
        log_path=log_path,
    )
    if status:
        raise RuntimeError(f"could not install polars=={cell.version}; see {log_path}")
    status, frozen, _ = _run_logged(
        ["uv", "pip", "freeze", "--python", sys.executable], cwd=repo_root, env=env, log_path=log_path
    )
    if status:
        raise RuntimeError(f"could not list installed packages; see {log_path}")
    installed = verify_installation(parse_freeze(frozen), cell.version)
    probe = [sys.executable, "-c", "import polars as pl;print(pl.__version__);print(pl.thread_pool_size())"]
    status, probed, _ = _run_logged(probe, cwd=repo_root, env=env, log_path=log_path)
    reported = probed.split()
    if status or reported != [cell.version, str(spec.thread_count)]:
        raise RuntimeError(f"Polars reports {reported}, expected {[cell.version, str(spec.thread_count)]}")
    installed["thread_pool_size"] = spec.thread_count
    return installed


class QuietHostRefused(RuntimeError):
    pass


class MatrixDeadlineReached(RuntimeError):
    pass


def admit_quiet_host(
    spec: MatrixSpec, admit: Callable[..., AdmissionResult] = admit_heavy_work
) -> dict[str, Any] | None:
    if spec.quiet_host is None:
        return None
    window = spec.quiet_wait_s
    result = admit(spec.quiet_host, retry_window_seconds=window, retry_interval_seconds=spec.quiet_sample_s)
    pressure = result.pressure
    admission = {
        "admitted": result.admitted,
        "samples": result.samples,
        "refusals": list(result.refusals),
        "available_gib": pressure.available_gib,
        "load_average_5m": pressure.load_average_5m,
        "pressure_level": pressure.pressure_level,
    }
    if not result.admitted:
        raise QuietHostRefused(f"host was not quiet within {window:g}s: {'; '.join(result.refusals)}")
    return admission


def check_invocation(spec: MatrixSpec, read: Callable[[], HostPressure] = read_host_pressure) -> dict[str, Any] | None:
    if spec.quiet_host is None:
        return None
    pressure = read()
    refusals = evaluate_admission(pressure, replace(spec.quiet_host, max_load_ratio=0.0, min_free_disk_gib=0.0))
    return {
        "passed": not refusals,
        "refusals": list(refusals),
        "available_gib": pressure.available_gib,
        "pressure_level": pressure.pressure_level,
    }


def dataset_layout(datagen_dir: Path) -> list[dict[str, Any]]:
    import pyarrow.parquet as pq

    entries: list[dict[str, Any]] = []
    for path in sorted(item for item in datagen_dir.rglob("*") if item.is_file()):
        entry: dict[str, Any] = {"path": path.relative_to(datagen_dir).as_posix(), "bytes": path.stat().st_size}
        if path.suffix == ".parquet":
            metadata = pq.ParquetFile(path).metadata
            entry["rows"] = metadata.num_rows
            entry["row_groups"] = metadata.num_row_groups
            entry["compression"] = metadata.row_group(0).column(0).compression if metadata.num_row_groups else None
        elif path.suffix == ".json":
            entry["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
        entries.append(entry)
    return entries


def _record_stop(manifest: dict[str, Any], where: Mapping[str, Any], reason: str) -> None:
    manifest.setdefault("stops", []).append(
        {**where, "stopped_at": datetime.now(tz=timezone.utc).isoformat(), "reason": reason}
    )


def run_cell(
    spec: MatrixSpec,
    cell: Cell,
    *,
    round_index: int,
    position: int,
    output_dir: Path,
    repo_root: Path,
    env: dict[str, str],
    log_path: Path,
    memory_limit_bytes: int | None = None,
    round_admission: dict[str, Any] | None = None,
) -> dict[str, Any]:
    installed = prepare_cell_environment(cell, spec, repo_root=repo_root, env=env, log_path=log_path)
    invocation_check = check_invocation(spec)
    spill_dir = output_dir / "spill" / f"round{round_index}-{cell.benchmark}-{cell.version}-{cell.setup}"
    if spill_dir.exists():
        shutil.rmtree(spill_dir)
    for subdir in (POLARS_TEMP_SUBDIR, PROCESS_TEMP_SUBDIR):
        (spill_dir / subdir).mkdir(parents=True)
    cell_env = {
        **env,
        "POLARS_TEMP_DIR": str(spill_dir / POLARS_TEMP_SUBDIR),
        "TMPDIR": str(spill_dir / PROCESS_TEMP_SUBDIR),
        "POLARS_MAX_THREADS": str(spec.thread_count),
    }
    command = cell_command(spec, cell)
    _append_log(log_path, f"$ {shlex.join(command)}\n")
    before = host_state(output_dir)
    started_at = datetime.now(tz=timezone.utc).isoformat()
    started = mono_time()
    with log_path.open("a", encoding="utf-8") as handle:
        process = subprocess.Popen(
            command,
            cwd=repo_root,
            env=cell_env,
            stdout=subprocess.PIPE,
            stderr=handle,
            text=True,
            start_new_session=True,
        )
        stdout_lines: list[str] = []
        reader = threading.Thread(target=lambda: stdout_lines.extend(process.stdout or []), daemon=True)
        reader.start()
        observed = monitor(
            spec, process, spill_dir, before["swap_out_bytes"], before["pressure_level"], memory_limit_bytes
        )
        reader.join(timeout=30)
    elapsed = elapsed_seconds(started)
    after = host_state(output_dir)
    output = "".join(stdout_lines)
    _append_log(log_path, output)
    _append_log(log_path, f"[exit={process.returncode} elapsed_s={elapsed:.3f}]\n")
    result_path = _find_optional_result_path(output, cwd=repo_root)
    extracted: dict[str, Any] = {}
    if result_path is not None:
        try:
            extracted = extract_result(json.loads(result_path.read_text(encoding="utf-8")), spec, cell)
        except (OSError, ValueError, TypeError):
            extracted = {}
    swap_growth_gib = max(0, after["swap_out_bytes"] - before["swap_out_bytes"]) / GIB
    peak_rss_gib = observed["peak_rss_bytes"] / GIB
    outcome = classify_outcome(
        spec,
        exit_code=process.returncode,
        timed_out=observed["timed_out"],
        safety_abort=observed["safety_abort"] or observed["memory_limit_abort"],
        result_ok=bool(extracted.get("result_ok")),
        peak_rss_gib=peak_rss_gib,
        swap_growth_gib=swap_growth_gib,
    )
    shutil.rmtree(spill_dir, ignore_errors=True)
    return {
        "round": round_index,
        "position": position,
        "benchmark": cell.benchmark,
        "version": cell.version,
        "setup": cell.setup,
        "engine": cell.engine,
        "scale": spec.scales[cell.benchmark],
        "started_at": started_at,
        "elapsed_s": round(elapsed, 3),
        "exit_code": process.returncode,
        "outcome": outcome,
        "host_safety_abort": observed["safety_abort"],
        "memory_limit_abort": observed["memory_limit_abort"],
        "memory_limit_gib": None if memory_limit_bytes is None else round(memory_limit_bytes / GIB, 3),
        "peak_rss_gib": round(peak_rss_gib, 3),
        "peak_footprint_gib": round(observed["peak_footprint_bytes"] / GIB, 3),
        "swap_out_growth_gib": round(swap_growth_gib, 3),
        "spill_peak_gib": round(observed["peak_spill_bytes"] / GIB, 3),
        "pressure_before": before["pressure_level"],
        "pressure_after": after["pressure_level"],
        "pressure_max": observed["max_pressure"],
        "load_1m_before": before["load_1m"],
        "free_disk_before_gib": before["free_disk_gib"],
        "free_disk_after_gib": after["free_disk_gib"],
        "installed": installed,
        **({"round_admission": round_admission} if round_admission is not None else {}),
        **({"invocation_check": invocation_check} if invocation_check is not None else {}),
        "result_path": result_path.relative_to(output_dir).as_posix()
        if result_path is not None and output_dir in result_path.parents
        else None,
        **{key: value for key, value in extracted.items() if key != "result_ok"},
    }


def _resumed_manifest(
    spec: MatrixSpec, output_dir: Path, *, shuffle_seed: int, first_round: int, rounds: int
) -> dict[str, Any]:
    path = output_dir / MANIFEST_NAME
    if not path.is_file():
        raise ValueError(f"no matrix manifest to resume in {output_dir}")
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if manifest.get("complete"):
        raise ValueError(f"the matrix in {output_dir} is already complete")
    expected = {
        "spec": json.loads(json.dumps(spec.snapshot())),
        "shuffle_seed": shuffle_seed,
        "first_round": first_round,
        "rounds": rounds,
        "host": json.loads(json.dumps(host_description())),
    }
    changed = sorted(key for key, value in expected.items() if manifest.get(key) != value)
    if changed:
        raise ValueError(f"cannot resume: {', '.join(changed)} differ from the recorded matrix")
    return manifest


def _resume_progress(
    spec: MatrixSpec, manifest: dict[str, Any], output_dir: Path
) -> tuple[set[tuple[int, Cell]], dict[tuple[int, Cell], int]]:
    retried: dict[tuple[int, Cell], int] = {}
    stopped = manifest.pop("in_flight", None)
    if stopped is not None:
        _record_stop(manifest, stopped, "stopped outside the runner")
        attempts = stopped.get("attempts", 1)
        if attempts >= OUTSIDE_STOP_ATTEMPTS:
            manifest["records"].append(_stopped_outside_runner(spec, stopped))
        else:
            retried[(stopped["round"], Cell(stopped["benchmark"], stopped["version"], stopped["setup"]))] = attempts + 1
        _write_json(output_dir / MANIFEST_NAME, manifest)
    recorded = {
        (record["round"], Cell(record["benchmark"], record["version"], record["setup"]))
        for record in manifest["records"]
    }
    return recorded, retried


def _stopped_outside_runner(spec: MatrixSpec, in_flight: dict[str, Any]) -> dict[str, Any]:
    cell = Cell(in_flight["benchmark"], in_flight["version"], in_flight["setup"])
    return {
        **in_flight,
        "engine": cell.engine,
        "scale": spec.scales[cell.benchmark],
        "exit_code": None,
        "outcome": "stopped-outside-runner",
        "peak_rss_gib": None,
        "swap_out_growth_gib": None,
    }


def _qualification_record(spec: MatrixSpec, qualification: Path, repo_root: Path) -> dict[str, str | None]:
    raw = qualification.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if not spec.qualification_commit_bound:
        if digest != spec.qualification_sha256:
            raise ValueError(f"qualification file hash {digest} differs from the spec")
        return {"sha256": digest, "benchbox_commit": None}
    recorded = json.loads(raw).get("probe", {}).get("benchbox_commit")
    head = _git(repo_root, "rev-parse", "HEAD")
    if recorded != head:
        raise ValueError(f"qualification was gated at commit {recorded}, but the checkout is at {head}")
    return {"sha256": digest, "benchbox_commit": recorded}


def _prepare_matrix_data(
    spec: MatrixSpec, *, output_dir: Path, repo_root: Path, env: dict[str, str], log_path: Path
) -> None:
    for name, scale in spec.benchmarks:
        status, _, _ = _run_logged(
            generate_command(spec.platform, name, scale), cwd=repo_root, env=env, log_path=log_path
        )
        if status:
            raise RuntimeError(f"data generation failed for {name}; see {log_path}")
    first_cell = Cell(spec.benchmark_ids[0], spec.baseline_version, "A")
    prepare_cell_environment(first_cell, spec, repo_root=repo_root, env=env, log_path=log_path)
    for name, scale in spec.benchmarks:
        status, _, _ = _run_logged(prime_command(spec, name, scale), cwd=repo_root, env=env, log_path=log_path)
        if status:
            raise RuntimeError(f"Parquet conversion failed for {name}; see {log_path}")
    _write_json(output_dir / "layout.json", {"files": dataset_layout(output_dir / "datagen")})


def _in_flight(round_index: int, position: int, cell: Cell, attempts: int) -> dict[str, Any]:
    return {
        "round": round_index,
        "position": position,
        "benchmark": cell.benchmark,
        "version": cell.version,
        "setup": cell.setup,
        "started_at": datetime.now(tz=timezone.utc).isoformat(),
        "attempts": attempts,
    }


def run_polars_matrix(
    spec: MatrixSpec,
    *,
    output_dir: Path,
    repo_root: Path,
    shuffle_seed: int,
    first_round: int,
    rounds: int,
    qualification: Path,
    resume: bool = False,
    deadline_s: float | None = None,
) -> dict[str, Any]:
    opened = mono_time()
    if output_dir == repo_root or repo_root in output_dir.parents:
        raise ValueError(f"output directory must be outside the checkout: {output_dir}")
    resumed = (
        _resumed_manifest(spec, output_dir, shuffle_seed=shuffle_seed, first_round=first_round, rounds=rounds)
        if resume
        else None
    )
    if resumed is None and output_dir.exists() and any(output_dir.iterdir()):
        raise ValueError(f"output directory must be new or empty: {output_dir}")
    if _git(repo_root, "status", "--porcelain", "--untracked-files=no"):
        raise ValueError("the checkout has uncommitted changes")
    qualification_record = _qualification_record(spec, qualification, repo_root)
    if resumed is not None and resumed.get("qualification", qualification_record) != qualification_record:
        raise ValueError("cannot resume: qualification differs from the recorded matrix")
    output_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy(qualification, output_dir / "qualification.json")
    log_path = output_dir / "matrix.log"
    env = os.environ.copy()
    env["BENCHBOX_OUTPUT_DIR"] = str(output_dir)
    env["PYTHONUNBUFFERED"] = "1"
    env["POLARS_MAX_THREADS"] = str(spec.thread_count)
    memory_limit_bytes = cell_memory_limit_bytes()

    _prepare_matrix_data(spec, output_dir=output_dir, repo_root=repo_root, env=env, log_path=log_path)
    timing = {"setup_s": round(elapsed_seconds(opened), 3), "quiet_wait_s": 0.0, "cells_s": 0.0}
    started = mono_time()

    pins = current_pins(repo_root, output_dir / "datagen", spec)
    if resumed is not None:
        check_pins(resumed["pins"], pins)
    manifest: dict[str, Any] = resumed or {
        "schema_version": "1",
        "created_at": datetime.now(tz=timezone.utc).isoformat(),
        "spec": spec.snapshot(),
        "qualification": qualification_record,
        "shuffle_seed": shuffle_seed,
        "workload_seed": None,
        "first_round": first_round,
        "rounds": rounds,
        "pins": pins,
        "host": host_description(),
        "round_order": {},
        "records": [],
        "complete": False,
    }
    recorded, retried = _resume_progress(spec, manifest, output_dir)
    for round_index in range(first_round, first_round + rounds):
        order = round_order(spec, shuffle_seed, round_index)
        manifest["round_order"][str(round_index)] = [cell.cell_id for cell in order]
        round_admission: dict[str, Any] | None = None
        for position, cell in enumerate(order, start=1):
            if (round_index, cell) in recorded:
                continue
            manifest["in_flight"] = _in_flight(round_index, position, cell, retried.get((round_index, cell), 1))
            _write_json(output_dir / MANIFEST_NAME, manifest)
            try:
                timing["cells_s"] = round(elapsed_seconds(started) - timing["quiet_wait_s"], 3)
                manifest["timing"] = timing
                if deadline_s is not None and timing["cells_s"] >= deadline_s:
                    raise MatrixDeadlineReached(f"deadline of {deadline_s:g}s of cell time reached before this cell")
                if round_admission is None:
                    waiting = mono_time()
                    try:
                        round_admission = admit_quiet_host(spec)
                    finally:
                        timing["quiet_wait_s"] = round(timing["quiet_wait_s"] + elapsed_seconds(waiting), 3)
                record = run_cell(
                    spec,
                    cell,
                    round_index=round_index,
                    position=position,
                    output_dir=output_dir,
                    repo_root=repo_root,
                    env=env,
                    log_path=log_path,
                    memory_limit_bytes=memory_limit_bytes,
                    round_admission=round_admission,
                )
            except BaseException as exc:
                _record_stop(manifest, manifest.pop("in_flight"), f"{type(exc).__name__}: {exc}")
                _write_json(output_dir / MANIFEST_NAME, manifest)
                raise
            where = manifest.pop("in_flight")
            manifest["records"].append(record)
            _write_json(output_dir / MANIFEST_NAME, manifest)
            try:
                check_pins(pins, current_pins(repo_root, output_dir / "datagen", spec))
            except BaseException as exc:
                _record_stop(manifest, where, f"after the cell: {type(exc).__name__}: {exc}")
                _write_json(output_dir / MANIFEST_NAME, manifest)
                raise
    timing["cells_s"] = round(elapsed_seconds(started) - timing["quiet_wait_s"], 3)
    manifest["timing"] = timing
    manifest["complete"] = True
    _write_json(output_dir / MANIFEST_NAME, manifest)
    return manifest


def _settle_data(output_dir: Path, *, keep_data: bool, failed: bool, resumable: bool = False) -> bool:
    stream = sys.stderr if failed else sys.stdout
    kept = f"Generated data kept at {output_dir / 'datagen'} and {output_dir / 'databases'}"
    if keep_data:
        print(kept, file=stream)
        return True
    if failed and resumable:
        print(f"{kept}; rerun with --resume to continue the matrix, or delete them", file=stream)
        return True
    try:
        remove_regenerable_data(output_dir)
    except OSError as exc:
        print(f"ERROR: could not remove generated data under {output_dir}: {exc}", file=sys.stderr)
        return False
    print(f"Generated data removed from {output_dir / 'datagen'} and {output_dir / 'databases'}", file=stream)
    return True


def _has_incomplete_manifest(output_dir: Path) -> bool:
    try:
        manifest = json.loads((output_dir / MANIFEST_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(manifest, dict) and not manifest.get("complete")


def _run_and_settle(
    run: Callable[[], dict[str, Any]],
    output_dir: Path,
    *,
    keep_data: bool,
    errors: tuple[type[BaseException], ...],
    settle: bool = True,
    resumable: bool = False,
    resuming: bool = False,
) -> dict[str, Any] | None:
    preexisting = output_dir.exists() and any(output_dir.iterdir())
    manifest: dict[str, Any] | None = None
    try:
        manifest = run()
    except errors as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
    finally:
        failed = manifest is None
        can_resume = failed and resumable and _has_incomplete_manifest(output_dir)
        untouched = (preexisting and not resuming) or (resuming and failed and not can_resume)
        removed = (
            _settle_data(output_dir, keep_data=keep_data, failed=failed, resumable=can_resume)
            if settle and not untouched
            else True
        )
    return manifest if removed else None


def main(
    argv: list[str] | None = None,
    *,
    spec: MatrixSpec | None = None,
    studies: Mapping[str, MatrixSpec] | None = None,
    description: str = CLI_DESCRIPTION,
) -> int:
    parser = argparse.ArgumentParser(description=description)
    if studies is not None:
        parser.add_argument(
            "--study",
            choices=sorted(studies),
            default=next(iter(studies)),
            help="Study spec to run (default: %(default)s)",
        )
    elif spec is None:
        parser.add_argument("--engine", choices=sorted(SPECS), required=True, help="Engine spec to run")
    parser.add_argument("--output-dir", type=Path, required=True, help="New output root outside the checkout")
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Continue the incomplete matrix recorded in --output-dir with the same seed, rounds and pins",
    )
    parser.add_argument("--dry-run", action="store_true", help="Print the planned commands without running them")
    parser.add_argument(
        "--deadline-s",
        type=float,
        default=None,
        help="Stop before starting a cell once this many seconds have passed; the stop is recorded",
    )
    parser.add_argument("--shuffle-seed", type=int, default=None, help="Seed for the per-round cell order only")
    parser.add_argument("--first-round", type=int, default=1, help="Index of the first round")
    parser.add_argument("--rounds", type=int, default=None, help="Number of rounds to run")
    parser.add_argument("--qualification", type=Path, default=None, help="Qualification file named by the spec")
    parser.add_argument(
        "--keep-data", action="store_true", help="Keep generated data and databases on success or failure"
    )
    parser.add_argument(
        "--benchmark",
        action="append",
        default=None,
        help="Run only this benchmark of the spec; repeat to select several",
    )
    args = parser.parse_args(argv)
    selected = spec or (studies[args.study] if studies is not None else SPECS[args.engine])
    if args.benchmark:
        try:
            selected = selected.select(args.benchmark)
        except ValueError as exc:
            parser.error(str(exc))
    repo_root = REPO_ROOT
    output_dir = args.output_dir.expanduser().resolve()
    if selected.setup_versions:
        rounds = args.rounds if args.rounds is not None else selected.effective_rounds
        if args.dry_run:
            if args.shuffle_seed is None:
                parser.error("--shuffle-seed is required for a setup-matrix dry run")
            print(
                "\n".join(
                    plan_lines(selected, shuffle_seed=args.shuffle_seed, first_round=args.first_round, rounds=rounds)
                )
            )
            return 0
        if args.shuffle_seed is None or args.qualification is None:
            parser.error("--shuffle-seed and --qualification are required unless --dry-run is given")
        qualification = args.qualification.expanduser().resolve()
        manifest = _run_and_settle(
            lambda: run_polars_matrix(
                selected,
                output_dir=output_dir,
                repo_root=repo_root,
                shuffle_seed=args.shuffle_seed,
                first_round=args.first_round,
                rounds=rounds,
                qualification=qualification,
                resume=args.resume,
                deadline_s=args.deadline_s,
            ),
            output_dir,
            keep_data=args.keep_data,
            errors=(OSError, RuntimeError, ValueError, subprocess.CalledProcessError),
            resumable=True,
            resuming=args.resume,
        )
        if manifest is None:
            return 1
        print(f"{selected.display_name} matrix complete: {len(manifest['records'])} runs")
        print(f"Manifest: {output_dir / 'matrix-manifest.json'}")
        return 0
    if args.resume:
        parser.error(f"--resume applies only to setup matrices; the {selected.display_name} spec has none")
    manifest = _run_and_settle(
        lambda: run_matrix(selected, output_dir=output_dir, repo_root=repo_root, dry_run=args.dry_run),
        output_dir,
        keep_data=args.keep_data,
        errors=(OSError, RuntimeError, ValueError, json.JSONDecodeError, subprocess.CalledProcessError),
        settle=not args.dry_run,
    )
    if manifest is None:
        return 1
    print(
        f"{selected.display_name} matrix {'planned' if args.dry_run else 'complete'}: "
        f"{len(manifest['records']) if not args.dry_run else manifest['expected_runs']} runs"
    )
    if not args.dry_run:
        print(f"Manifest: {output_dir / 'matrix-manifest.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
