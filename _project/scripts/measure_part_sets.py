from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import statistics
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from measure_datagen_and_parquet import (
    _defer_spawn_interrupts,
    _install_termination_handlers,
    _parse_peak_rss_mib,
    _spawn_worker,
)

from benchbox.core.native_parts import generate_part_slice, parse_part_spec, verify_part_set
from benchbox.utils.clock import elapsed_seconds, mono_time
from benchbox.utils.native_datagen import NativeLibraryRequest, load_benchbox_datagen, write_native_tables
from benchbox.utils.process_group import kill_process_group

PARTS = 4
BENCHMARKS = ("tpch", "tpcds")
WORKER_COUNTS = (1, 2, 4)
BYTES_PER_SCALE = {"tpch": 1.3e9, "tpcds": 1.4e9}
DISK_HEADROOM = 1.25
HASH_CHUNK = 8 * 1024 * 1024
DEFAULT_ROOT = Path(os.environ.get("BENCHBOX_OUTPUT_DIR", "~/Developer/benchmark_runs")).expanduser()
METADATA_PREFIXES = ("_datagen_manifest", ".part-attempt-", ".benchbox")
THREAD_SETTINGS = ("RAYON_NUM_THREADS", "OMP_NUM_THREADS", "OMP_THREAD_LIMIT", "MALLOC_ARENA_MAX")


def _hash_file(path: Path) -> dict[str, Any]:
    digest = hashlib.sha256()
    size = 0
    lines = 0
    with path.open("rb") as handle:
        while chunk := handle.read(HASH_CHUNK):
            digest.update(chunk)
            size += len(chunk)
            lines += chunk.count(b"\n")
    return {"bytes": size, "sha256": digest.hexdigest(), "newlines": lines}


def _data_files(directory: Path) -> list[Path]:
    return sorted(p for p in directory.iterdir() if p.is_file() and not p.name.startswith(METADATA_PREFIXES))


def _inventory(directory: Path) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    start = mono_time()
    files = {path.name: _hash_file(path) for path in _data_files(directory)}
    total = sum(entry["bytes"] for entry in files.values())
    return files, {"hash_s": round(elapsed_seconds(start), 4), "bytes_hashed": total, "files": len(files)}


def _table_of(name: str) -> str:
    return name.split(".", 1)[0]


def _table_rows(files: dict[str, dict[str, Any]], key: str) -> dict[str, int]:
    totals: dict[str, int] = {}
    for name, entry in files.items():
        totals[_table_of(name)] = totals.get(_table_of(name), 0) + entry[key]
    return dict(sorted(totals.items()))


def _compare(local: dict[str, dict[str, Any]], other: dict[str, dict[str, Any]]) -> dict[str, Any]:
    differences: dict[str, Any] = {
        "missing": sorted(local.keys() - other.keys()),
        "unexpected": sorted(other.keys() - local.keys()),
        "size": sorted(n for n in local.keys() & other.keys() if local[n]["bytes"] != other[n]["bytes"]),
        "sha256": sorted(n for n in local.keys() & other.keys() if local[n]["sha256"] != other[n]["sha256"]),
    }
    local_rows, other_rows = _table_rows(local, "newlines"), _table_rows(other, "newlines")
    differences["row_totals"] = sorted(
        t for t in local_rows.keys() | other_rows.keys() if local_rows.get(t) != other_rows.get(t)
    )
    return {"identical": not any(differences.values()), "differences": differences}


def _stamp_files(directory: Path) -> list[dict[str, Any]]:
    entries = []
    for stamp in sorted(directory.glob("_datagen_manifest.part-*.json")):
        entries.extend(json.loads(stamp.read_text(encoding="utf-8"))["files"])
    return entries


def _worker_local(benchmark: str, scale: float, output: Path, threads: int | None) -> dict[str, Any]:
    start = mono_time()
    generation = write_native_tables(NativeLibraryRequest(benchmark, scale), output, parts=PARTS, threads=threads)
    wall = elapsed_seconds(start)
    rows = {table: file.rows for table, file in generation.files.items()}
    return {"generate_s": round(wall, 4), "reported_rows": rows, "library_version": generation.version}


def _worker_part(benchmark: str, scale: float, output: Path, selection: str) -> dict[str, Any]:
    start = mono_time()
    generate_part_slice(benchmark, scale, output, parse_part_spec(selection))
    return {"generate_s": round(elapsed_seconds(start), 4), "selection": selection}


def _worker_first_batch(benchmark: str, scale: float, table: str, part: int, parts: int) -> dict[str, Any]:
    import pyarrow as pa

    module = load_benchbox_datagen()
    start = mono_time()
    stream = module.generate_table(benchmark, table, scale, part=part, parts=parts)
    reader = pa.RecordBatchReader.from_stream(stream)
    created = elapsed_seconds(start)
    batch = reader.read_next_batch()
    first = elapsed_seconds(start)
    return {
        "part": part,
        "parts": parts,
        "table": table,
        "create_s": round(created, 6),
        "first_batch_s": round(first, 6),
        "first_batch_rows": batch.num_rows,
        "first_batch_bytes": batch.nbytes,
    }


def _run_worker(args: argparse.Namespace) -> None:
    if args.worker == "local":
        result = _worker_local(args.benchmark, args.scale, Path(args.output), args.threads)
    elif args.worker == "part":
        result = _worker_part(args.benchmark, args.scale, Path(args.output), args.selection)
    else:
        result = _worker_first_batch(args.benchmark, args.scale, args.table, args.part, args.parts)
    print("RESULT:" + json.dumps(result), flush=True)


def _worker_command(args: argparse.Namespace, mode: str, extra: list[str]) -> list[str]:
    command = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--worker",
        mode,
        "--benchmark",
        args.current_benchmark,
        "--scale",
        repr(args.current_scale),
        *extra,
    ]
    timer = Path("/usr/bin/time")
    return [str(timer), "-l" if sys.platform == "darwin" else "-v", *command] if timer.exists() else command


def _spawn(command: list[str]) -> Any:
    with _defer_spawn_interrupts():
        return _spawn_worker(command)


def _collect(proc: Any, started: float, timeout: float) -> dict[str, Any]:
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_process_group(proc)
        proc.communicate()
        return {"status": "timeout", "proc_wall_s": round(elapsed_seconds(started), 4)}
    except BaseException:
        kill_process_group(proc)
        proc.wait()
        raise
    payload: dict[str, Any] = {
        "status": "ok" if proc.returncode == 0 else "error",
        "returncode": proc.returncode,
        "proc_wall_s": round(elapsed_seconds(started), 4),
        "peak_rss_mib": _parse_peak_rss_mib(stderr),
    }
    for line in stdout.splitlines():
        if line.startswith("RESULT:"):
            payload.update(json.loads(line[len("RESULT:") :]))
            break
    else:
        payload["status"] = "error"
    if payload["status"] != "ok":
        payload["stderr_tail"] = stderr[-800:]
    return payload


def _run_concurrent(commands: list[list[str]], timeout: float) -> tuple[list[dict[str, Any]], float]:
    start = mono_time()
    procs = [_spawn(command) for command in commands]
    with ThreadPoolExecutor(max_workers=len(procs)) as pool:
        results = list(pool.map(lambda proc: _collect(proc, start, timeout), procs))
    return results, elapsed_seconds(start)


def _selections(workers: int) -> list[str]:
    size = PARTS // workers
    return [
        f"{i * size + 1}/{PARTS}" if size == 1 else f"{i * size + 1}-{(i + 1) * size}/{PARTS}" for i in range(workers)
    ]


def _imbalance(results: list[dict[str, Any]], key: str) -> dict[str, Any]:
    values = [r[key] for r in results if key in r]
    mean = statistics.fmean(values) if values else 0.0
    return {
        "min": round(min(values), 4) if values else None,
        "max": round(max(values), 4) if values else None,
        "max_over_mean": round(max(values) / mean, 4) if mean else None,
    }


def _worker_bytes(directory: Path, workers: int) -> list[int]:
    totals = [0] * workers
    size = PARTS // workers
    for entry in _stamp_files(directory):
        totals[(entry["part"] - 1) // size] += entry["bytes"]
    return totals


def _verify(directory: Path, benchmark: str, scale: float) -> dict[str, Any]:
    module = load_benchbox_datagen()
    start = mono_time()
    expected = dict(module.row_counts(benchmark, scale))
    row_counts_s = elapsed_seconds(start)
    start = mono_time()
    verify_part_set(directory)
    return {
        "row_counts_s": round(row_counts_s, 4),
        "verify_part_set_s": round(elapsed_seconds(start), 4),
        "expected_rows": expected,
    }


def _measure_part_set(
    args: argparse.Namespace, local_files: dict[str, dict[str, Any]], workers: int, root: Path
) -> dict[str, Any]:
    directory = root / f"parts_{workers}"
    commands = [
        _worker_command(args, "part", ["--output", str(directory), "--selection", selection])
        for selection in _selections(workers)
    ]
    results, wall = _run_concurrent(commands, args.timeout)
    entry: dict[str, Any] = {"workers": workers, "generation_wall_s": round(wall, 4), "worker_results": results}
    if any(r["status"] != "ok" for r in results):
        entry["identical"] = False
        return entry
    entry["worker_bytes"] = _worker_bytes(directory, workers)
    entry["worker_imbalance"] = {
        "proc_wall_s": _imbalance(results, "proc_wall_s"),
        "generate_s": _imbalance(results, "generate_s"),
        "bytes_max_over_mean": round(max(entry["worker_bytes"]) / statistics.fmean(entry["worker_bytes"]), 4),
    }
    entry["peak_rss_mib"] = {
        "max": max((r["peak_rss_mib"] or 0) for r in results),
        "sum": sum((r["peak_rss_mib"] or 0) for r in results),
    }
    entry["verification"] = _verify(directory, args.current_benchmark, args.current_scale)
    files, hashing = _inventory(directory)
    entry["comparison_hashing"] = hashing
    stamp_bytes = sum(item["bytes"] for item in _stamp_files(directory))
    entry["bytes"] = {
        "generated": stamp_bytes,
        "reread_by_verification": stamp_bytes,
        "reread_by_comparison": hashing["bytes_hashed"],
        "reread_ratio": round((stamp_bytes + hashing["bytes_hashed"]) / stamp_bytes, 4) if stamp_bytes else None,
    }
    stamp_rows = {}
    for item in _stamp_files(directory):
        stamp_rows[item["table"]] = stamp_rows.get(item["table"], 0) + item["rows"]
    entry["stamp_rows_match_library"] = stamp_rows == entry["verification"]["expected_rows"]
    entry.update(_compare(local_files, files))
    entry["identical"] = entry["identical"] and entry["stamp_rows_match_library"]
    shutil.rmtree(directory)
    return entry


def _free_bytes(path: Path) -> int:
    return shutil.disk_usage(path).free


def _require_disk(root: Path, needed: float, label: str) -> None:
    free = _free_bytes(root)
    if free < needed * DISK_HEADROOM:
        raise SystemExit(
            f"Insufficient disk for {label}: need about {int(needed * DISK_HEADROOM) / 1e9:.1f} GB, "
            f"{free / 1e9:.1f} GB free under {root}"
        )


def _measure_cell(args: argparse.Namespace, benchmark: str, scale: float, root: Path) -> dict[str, Any]:
    args.current_benchmark, args.current_scale = benchmark, scale
    estimate = BYTES_PER_SCALE[benchmark] * scale
    _require_disk(root, estimate, f"{benchmark} sf{scale:g} local reference")
    local_dir = root / "local"
    command = _worker_command(
        args, "local", ["--output", str(local_dir)] + (["--threads", str(args.threads)] if args.threads else [])
    )
    start = mono_time()
    (local,), _ = _run_concurrent([command], args.timeout)
    cell: dict[str, Any] = {"benchmark": benchmark, "scale_factor": scale, "parts": PARTS, "local": local}
    if local["status"] != "ok":
        cell["ok"] = False
        return cell
    local_files, hashing = _inventory(local_dir)
    cell["local"]["hashing"] = hashing
    cell["local"]["rows_by_newlines"] = _table_rows(local_files, "newlines")
    cell["local"]["rows_reported"] = local["reported_rows"]
    cell["local"]["rows_consistent"] = local["reported_rows"] == cell["local"]["rows_by_newlines"]
    shutil.rmtree(local_dir)
    _require_disk(root, hashing["bytes_hashed"], f"{benchmark} sf{scale:g} part set")
    cell["part_sets"] = [_measure_part_set(args, local_files, workers, root) for workers in args.workers]
    cell["ok"] = cell["local"]["rows_consistent"] and all(entry["identical"] for entry in cell["part_sets"])
    cell["cell_wall_s"] = round(elapsed_seconds(start), 4)
    return cell


def _measure_first_batch(args: argparse.Namespace, root: Path) -> dict[str, Any]:
    args.current_benchmark, args.current_scale = "ssb", args.ssb_scale
    runs: dict[str, list[dict[str, Any]]] = {"early": [], "late": []}
    for repeat in range(args.ssb_repeats):
        order = (("early", 1), ("late", PARTS)) if repeat % 2 == 0 else (("late", PARTS), ("early", 1))
        for label, part in order:
            command = _worker_command(
                args, "first_batch", ["--table", args.ssb_table, "--part", str(part), "--parts", str(PARTS)]
            )
            (result,), _ = _run_concurrent([command], args.timeout)
            runs[label].append(result)
    summary = {}
    for label, results in runs.items():
        ok = [r for r in results if r["status"] == "ok"]
        summary[label] = {
            "runs": results,
            "median_first_batch_s": round(statistics.median(r["first_batch_s"] for r in ok), 6) if ok else None,
        }
    early, late = summary["early"]["median_first_batch_s"], summary["late"]["median_first_batch_s"]
    summary["late_over_early"] = round(late / early, 4) if early and late else None
    summary["ok"] = all(r["status"] == "ok" for results in runs.values() for r in results)
    return {"benchmark": "ssb", "scale_factor": args.ssb_scale, "table": args.ssb_table, "parts": PARTS, **summary}


def _host_settings() -> dict[str, Any]:
    module = load_benchbox_datagen()
    memory = None
    if hasattr(os, "sysconf") and "SC_PHYS_PAGES" in os.sysconf_names:
        memory = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    return {
        "platform": platform.platform(),
        "machine": platform.machine(),
        "python": platform.python_version(),
        "cpu_count": os.cpu_count(),
        "physical_memory_bytes": memory,
        "datagen_version": str(module.__version__),
        "datagen_module": str(Path(module.__file__).parent),
        "threads_argument": None,
        "environment": {key: os.environ[key] for key in THREAD_SETTINGS if key in os.environ},
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Compare local parts=4 generation with independent part-set processes")
    parser.add_argument("--benchmarks", nargs="+", choices=BENCHMARKS, default=list(BENCHMARKS))
    parser.add_argument("--scales", nargs="+", type=float, default=[1.0])
    parser.add_argument("--workers", nargs="+", type=int, choices=WORKER_COUNTS, default=list(WORKER_COUNTS))
    parser.add_argument("--threads", type=int, default=None)
    parser.add_argument("--timeout", type=float, default=7200.0)
    parser.add_argument("--work-root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--skip-ssb", action="store_true")
    parser.add_argument("--ssb-scale", type=float, default=1.0)
    parser.add_argument("--ssb-table", default="lineorder")
    parser.add_argument("--ssb-repeats", type=int, default=3)
    parser.add_argument("--worker", choices=("local", "part", "first_batch"))
    parser.add_argument("--benchmark")
    parser.add_argument("--scale", type=float)
    parser.add_argument("--output")
    parser.add_argument("--selection")
    parser.add_argument("--table")
    parser.add_argument("--part", type=int)
    parser.add_argument("--parts", type=int)
    return parser


def main() -> int:
    args = _parser().parse_args()
    if args.worker:
        _run_worker(args)
        return 0
    root = args.work_root.expanduser()
    root.mkdir(parents=True, exist_ok=True)
    report: dict[str, Any] = {"host": _host_settings(), "cells": [], "ssb_first_batch": None}
    report["host"]["threads_argument"] = args.threads
    with tempfile.TemporaryDirectory(dir=root, prefix="part-sets-") as work:
        work_root = Path(work)
        for scale in args.scales:
            for benchmark in args.benchmarks:
                report["cells"].append(_measure_cell(args, benchmark, scale, work_root))
        if not args.skip_ssb:
            report["ssb_first_batch"] = _measure_first_batch(args, work_root)
    report["ok"] = all(cell["ok"] for cell in report["cells"]) and (
        report["ssb_first_batch"] is None or report["ssb_first_batch"]["ok"]
    )
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    _install_termination_handlers()
    sys.exit(main())
