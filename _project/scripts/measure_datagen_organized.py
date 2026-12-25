from __future__ import annotations

import argparse
import hashlib
import importlib
import importlib.metadata
import importlib.util
import io
import json
import math
import os
import platform
import select
import shutil
import signal
import socket
import stat
import statistics
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import unquote
from zipfile import BadZipFile, ZipFile

import numpy as np
import psutil
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from _project.scripts.organized_datagen_cases import (
    CASES,
    CODEC,
    ORGANIZED_FACTOR,
    PLAIN_BUDGETS,
    SCALES,
    Case,
    organized_budget,
)
from benchbox.core.manifest import ManifestV2, load_manifest, upgrade_v1_to_v2
from benchbox.core.runner.runner import get_table_schemas_from_benchmark
from benchbox.utils.clock import elapsed_seconds, mono_time
from benchbox.utils.datagen_backend import NATIVE_BACKEND_NAME
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME
from benchbox.utils.format_converters.base import normalize_schema_columns
from benchbox.utils.hive_paths import HIVE_NULL_PARTITION, hive_parquet_select, hive_partition_keys
from benchbox.utils.host_lock import OWNER_ENV, LockOwnershipError, _inherits_lock, default_lock_path
from benchbox.utils.native_datagen import (
    DATA_ORGANIZATION_ENV,
    PARQUET_LAYOUT_HASH_KEY,
    PARQUET_ROW_GROUP_ROWS,
    PARQUET_WRITER_METADATA_KEY,
    bind_datagen_backend,
)
from benchbox.utils.process_group import kill_process_group

ARMS = ("plain", "organized")
NATIVE_WRITER = b"benchbox-datagen-0"
LAYOUT_SPEC_KEY = b"benchbox.layout_spec"
THREAD_ENV = ("RAYON_NUM_THREADS", "RAYON_RS_NUM_CPUS", "OMP_NUM_THREADS", "OMP_THREAD_LIMIT", "ARROW_IO_THREADS")
RSS_INTERVAL_S = 0.02
SCRATCH_INTERVAL_S = 0.25
STANDARD_LINUX_VCPUS = 4
WORK_START = "work-start"
WORK_END = "work-end"
REPO = Path(__file__).resolve().parents[2]
MIB = 1 << 20
VALIDATION_MEMORY_SHARE = 0.6
VALIDATION_MEMORY_CEILING_MIB = 3072
VALIDATION_SLICE_BYTES = 512 * MIB
VALIDATION_THREADS = 4
WARMUP_SCALE = 0.01
KEY_BATCH_ROWS = 65_536
BYTECODE_NOTE = (
    f"One Python bytecode cache serves every worker of the run and both arms of each case are run once, untimed, at "
    f"SF {WARMUP_SCALE} before its first timed sample, so the timed window excludes compiling Python source."
)
CODEC_NOTE = "Both arms write Zstandard. The plain Parquet budgets were measured with Snappy and are unchanged."


class InvalidLayout(ValueError):
    pass


class ContentMismatch(ValueError):
    pass


def _worker_env(*, qualified: bool = False) -> dict[str, str]:
    if qualified:
        allowed = ("HOME", "PATH", "USER", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "VIRTUAL_ENV")
        return {key: os.environ[key] for key in allowed if key in os.environ} | {DATA_ORGANIZATION_ENV: ""}
    return {
        **{key: value for key, value in os.environ.items() if key not in THREAD_ENV and not key.startswith("DSS_")},
        DATA_ORGANIZATION_ENV: "",
    }


def _manifest(root: Path) -> ManifestV2:
    manifest = load_manifest(root / MANIFEST_FILENAME)
    return manifest if isinstance(manifest, ManifestV2) else upgrade_v1_to_v2(manifest)


def _source(root: Path, name: str) -> Path:
    try:
        path = (root / name).resolve()
    except RuntimeError as exc:
        raise ValueError(f"cyclic output path: {name}") from exc
    if not path.is_relative_to(root) or not path.is_file() or path.stat().st_size == 0:
        raise ValueError(f"missing, empty or out-of-tree output: {name}")
    return path


def _worker_peak_rss() -> int:
    if sys.platform == "win32":
        return psutil.Process().memory_info().peak_wset

    import resource

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return int(peak) * (1 if sys.platform == "darwin" else 1024)


def _linux_cpu_capacity(root: Path, membership: str) -> float | None:
    group = next((line[3:] for line in membership.splitlines() if line.startswith("0::")), None)
    if not group or not group.startswith("/") or ".." in Path(group).parts:
        return None
    path = root / group.lstrip("/")
    with (path / "cgroup.procs").open(encoding="ascii") as processes:
        pid = str(os.getpid())
        if not any(line.strip() == pid for line in processes):
            return None
    capacity = float(os.cpu_count() or 0)
    while True:
        try:
            limit = (path / "cpu.max").read_text(encoding="ascii")
        except FileNotFoundError:
            if not path.is_dir():
                return None
        else:
            quota, period = limit.split()
            if quota != "max":
                capacity = min(capacity, int(quota) / int(period))
        if path == root:
            return capacity
        path = path.parent


def _cpu_scope() -> dict[str, Any]:
    affinity = psutil.Process().cpu_affinity() if sys.platform == "linux" else None
    capacity = None
    if affinity is not None:
        try:
            capacity = _linux_cpu_capacity(
                Path("/sys/fs/cgroup"), Path("/proc/self/cgroup").read_text(encoding="utf-8")
            )
        except OSError:
            capacity = None
    return {
        "cpu_capacity": capacity,
        "available_cpus": len(affinity) if affinity is not None else os.cpu_count(),
        "affinity": affinity,
        "arrow_cpu_pool": pa.cpu_count(),
        "arrow_io_pool": pa.io_thread_count(),
        "arrow_memory_pool": pa.default_memory_pool().backend_name,
    }


def _measure(case_name: str, scale: float, root: Path, arm: str) -> None:
    import benchbox_datagen

    case = CASES[case_name]
    module, _, name = case.benchmark.partition(":")
    cls = getattr(importlib.import_module(module), name)
    options = {"data_organization": case.config()} if arm == "organized" else {}
    scope = _cpu_scope()
    setup_rss = _worker_peak_rss()
    (root / WORK_START).touch()
    start = mono_time()
    try:
        benchmark = cls(scale_factor=scale, output_dir=root / "data", **options)
        bind_datagen_backend(
            benchmark,
            NATIVE_BACKEND_NAME,
            benchbox_datagen.__version__,
            table_format="parquet",
            parquet_codec=CODEC,
        )
        benchmark.generate_data()
        wall = elapsed_seconds(start)
        worker_peak = _worker_peak_rss()
    finally:
        (root / WORK_END).touch()
    data = Path(benchmark.output_dir).resolve()
    if not data.is_relative_to(root.resolve()) or data == root.resolve():
        raise ValueError(f"generator output is outside the sample directory: {data}")
    manifest = _manifest(data)
    (root / "receipt.json").write_text(
        json.dumps(
            {
                "data": str(data.relative_to(root.resolve())),
                "columns": {
                    table: [column["name"] for column in normalize_schema_columns(schema)]
                    for table, schema in get_table_schemas_from_benchmark(benchmark).items()
                },
                "wall_s": wall,
                "worker_setup_peak_rss_mib": setup_rss / MIB,
                "worker_peak_rss_mib": worker_peak / MIB,
                "cpu_scope": scope,
                "pyarrow": pa.__version__,
                "backend_version": benchbox_datagen.__version__,
                "backend_module": str(Path(benchbox_datagen.__file__).resolve()),
                "reported_parallel": manifest.parallel,
                "reported_seed": manifest.extra_fields.get("native_seed"),
            }
        ),
        encoding="utf-8",
    )


def _output_files(data: Path) -> tuple[ManifestV2, dict[str, list[tuple[Path, dict[str, Any]]]]]:
    manifest = _manifest(data)
    files = {}
    listed = []
    for table, entries in manifest.tables.items():
        if set(entries.formats) != {"parquet"} or not entries.formats["parquet"]:
            raise InvalidLayout(f"{table} is not listed as Parquet only: {sorted(entries.formats)}")
        files[table] = [(_source(data, entry.path), entry.metadata) for entry in entries.formats["parquet"]]
        listed.extend(path for path, _ in files[table])
    if len(set(listed)) != len(listed) or set(listed) != {path.resolve() for path in _parquet_paths(data)}:
        raise InvalidLayout("Parquet files on disk differ from the manifest")
    return manifest, files


def _check_footer(path: Path, entry: Mapping[str, Any], spec: Mapping[str, Any] | None) -> None:
    metadata = pq.read_metadata(path)
    stamps = metadata.metadata or {}
    if stamps.get(PARQUET_WRITER_METADATA_KEY) != NATIVE_WRITER:
        raise InvalidLayout(f"missing native writer stamp: {path.name}")
    recorded = stamps.get(LAYOUT_SPEC_KEY)
    if spec is None:
        if recorded is not None or PARQUET_LAYOUT_HASH_KEY in stamps:
            raise InvalidLayout(f"plain table carries a layout stamp: {path.name}")
    elif recorded is None or json.loads(recorded) != spec:
        raise InvalidLayout(f"layout stamp differs from the committed layout: {path.name}: {recorded}")
    elif stamps.get(PARQUET_LAYOUT_HASH_KEY, b"").decode() != entry.get("layout_hash"):
        raise InvalidLayout(f"layout hash differs from the manifest: {path.name}")
    groups = [metadata.row_group(index) for index in range(metadata.num_row_groups)]
    rows = [group.num_rows for group in groups]
    if any(count != PARQUET_ROW_GROUP_ROWS for count in rows[:-1]) or any(
        not 0 < count <= PARQUET_ROW_GROUP_ROWS for count in rows
    ):
        raise InvalidLayout(f"row groups break the {PARQUET_ROW_GROUP_ROWS}-row rule: {path.name}: {rows}")
    codecs = {group.column(index).compression for group in groups for index in range(group.num_columns)}
    if codecs - {CODEC.upper()}:
        raise InvalidLayout(f"unexpected Parquet compression: {path.name}: {sorted(codecs)}")


def _table_schema(table: str, paths: Sequence[Path]) -> pa.Schema:
    first, *others = [pq.read_schema(path).remove_metadata() for path in paths]
    if any(not schema.equals(first) for schema in others):
        raise ContentMismatch(f"{table} files disagree on the schema")
    return first


def _check_schemas(
    case: Case,
    plain: Mapping[str, Sequence[Path]],
    organized: Mapping[str, Sequence[Path]],
    columns: Mapping[str, Sequence[str]],
) -> None:
    for table in plain:
        names = columns[table]
        expected = _table_schema(table, plain[table])
        if expected.names != list(names):
            raise ContentMismatch(f"{table} columns differ from the declared schema: {expected.names}")
        if table == case.table:
            for difference in case.differences:
                index = expected.get_field_index(difference.column)
                field = expected.field(index)
                if str(field.type) != difference.plain:
                    raise ContentMismatch(f"{table}.{difference.column} is not {difference.plain} in the plain arm")
                expected = expected.set(index, field.with_type(pa.type_for_alias(difference.organized)))
            for name in case.partition:
                expected = expected.remove(expected.get_field_index(name))
        actual = _table_schema(table, organized[table])
        if not actual.equals(expected):
            raise ContentMismatch(f"{table} schema differs between the arms: {actual} != {expected}")


def _sql_paths(paths: Sequence[Path]) -> str:
    return "[" + ", ".join("'" + str(path).replace("'", "''") + "'" for path in paths) + "]"


def _identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _validation_memory_mib(total_bytes: int | None = None) -> int:
    share = int((total_bytes or psutil.virtual_memory().total) * VALIDATION_MEMORY_SHARE) // MIB
    return min(share, VALIDATION_MEMORY_CEILING_MIB)


def _slices(paths: Sequence[Path]) -> int:
    return -(-sum(path.stat().st_size for path in paths) // VALIDATION_SLICE_BYTES)


def _missing_rows(connection: Any, left: str, right: str, slices: int) -> int:
    missing = 0
    for index in range(slices):
        rows, others = (
            f"SELECT * FROM ({side}) AS side WHERE hash(side) % {slices} = {index}" for side in (left, right)
        )
        ((count,),) = connection.execute(f"SELECT count(*) FROM (({rows}) EXCEPT ALL ({others}))").fetchall()
        missing += count
    return missing


def _check_content(
    case: Case, plain: Mapping[str, Sequence[Path]], organized: Mapping[str, Sequence[Path]], scratch: Path
) -> dict[str, int]:
    import duckdb

    counts = {}
    mismatches = []
    config = {
        "memory_limit": f"{_validation_memory_mib()}MiB",
        "threads": VALIDATION_THREADS,
        "temp_directory": str(scratch),
        "preserve_insertion_order": False,
    }
    with duckdb.connect(config=config) as connection:
        for table, paths in plain.items():
            left = f"SELECT * FROM read_parquet({_sql_paths(paths)}, hive_partitioning=false)"
            right = f"SELECT * FROM read_parquet({_sql_paths(organized[table])}, hive_partitioning=false)"
            differences = case.differences if table == case.table else ()
            if differences:
                casts = ", ".join(
                    f"CAST({_identifier(d.column)} AS {d.cast}) AS {_identifier(d.column)}" for d in differences
                )
                left = left.replace("SELECT *", f"SELECT * REPLACE ({casts})", 1)
            if table == case.table and case.partition:
                types = {row[0]: row[1] for row in connection.execute(f"DESCRIBE {left}").fetchall()}
                right = hive_parquet_select(organized[table], types)
                if right is None:
                    raise InvalidLayout(f"{table} is not Hive partitioned")
            present = ", ".join(["count(*)", *(f"count({_identifier(d.column)})" for d in differences)])
            try:
                (plain_counts,) = connection.execute(f"SELECT {present} FROM ({left})").fetchall()
                (organized_counts,) = connection.execute(f"SELECT {present} FROM ({right})").fetchall()
                missing = _missing_rows(connection, left, right, _slices([*paths, *organized[table]]))
            except duckdb.ConversionException as exc:
                raise ContentMismatch(f"{table}: {exc}") from exc
            counts[table] = plain_counts[0]
            extra = organized_counts[0] - plain_counts[0] + missing
            if missing or extra or not counts[table] or plain_counts != organized_counts:
                mismatches.append(
                    f"{table}: {plain_counts} plain and {organized_counts} organized row and value counts, "
                    f"{missing} missing, {extra} extra"
                )
        if mismatches:
            raise ContentMismatch("; ".join(mismatches))
        if case.partition:
            names = ", ".join(f"CAST({_identifier(name)} AS VARCHAR)" for name in case.partition)
            expected = {
                tuple(HIVE_NULL_PARTITION if value is None else value for value in row)
                for row in connection.execute(
                    f"SELECT DISTINCT {names} FROM read_parquet({_sql_paths(plain[case.table])}, "
                    "hive_partitioning=false)"
                ).fetchall()
            }
            _check_hive_directories(case, organized[case.table], expected)
    return counts


def _check_hive_directories(case: Case, paths: Sequence[Path], expected: set[tuple[str, ...]]) -> None:
    directories = {path.parent for path in paths}
    combinations = []
    for directory in directories:
        sample = next(path for path in paths if path.parent == directory)
        if hive_partition_keys(sample) != case.partition:
            raise InvalidLayout(f"wrong Hive directory keys: {sample}")
        levels = directory.parts[-len(case.partition) :]
        combinations.append(tuple(unquote(level.partition("=")[2]) for level in levels))
    if len(set(combinations)) != len(combinations) or set(combinations) != expected:
        raise InvalidLayout(f"Hive directories do not hold one key combination each: {sorted(combinations)}")


def _key_batches(paths: Sequence[Path], columns: Sequence[str]) -> Iterator[pa.Table]:
    for path in paths:
        with pq.ParquetFile(path) as parquet:
            for batch in parquet.iter_batches(batch_size=KEY_BATCH_ROWS, columns=list(columns)):
                yield pa.Table.from_batches([batch]).select(list(columns))


def _check_sorted(paths: Sequence[Path], columns: Sequence[str]) -> None:
    ordering = [(column, "ascending") for column in columns]
    previous = None
    for batch in _key_batches(paths, columns):
        window = batch if previous is None else pa.concat_tables([previous, batch])
        indices = pc.sort_indices(window, sort_keys=ordering, null_placement="at_end").to_numpy()
        if (indices[1:] < indices[:-1]).any():
            raise InvalidLayout(f"rows are not sorted by {list(columns)}: {paths[0].parent.name}")
        previous = window.slice(window.num_rows - 1).combine_chunks()


def _coordinate(column: pa.ChunkedArray) -> np.ndarray:
    array = column.combine_chunks()
    kind = array.type
    if pa.types.is_string(kind) or pa.types.is_large_string(kind):
        encoded = pc.dictionary_encode(array)
        prefixes = np.array(
            [int.from_bytes(value.encode()[:8].ljust(8, b"\0"), "big") for value in encoded.dictionary.to_pylist()]
            or [0],
            dtype=np.uint64,
        )
        return prefixes[encoded.indices.fill_null(0).to_numpy(zero_copy_only=False)]
    if pa.types.is_date32(kind):
        array = array.cast(pa.int32())
    elif not (pa.types.is_integer(kind) or pa.types.is_boolean(kind) or pa.types.is_timestamp(kind)):
        raise InvalidLayout(f"no independent clustering key for column type {kind}")
    if pa.types.is_unsigned_integer(kind) or pa.types.is_boolean(kind):
        return array.cast(pa.uint64()).fill_null(0).to_numpy(zero_copy_only=False)
    signed = array.cast(pa.int64()).fill_null(0).to_numpy(zero_copy_only=False)
    return signed.astype(np.uint64) ^ np.uint64(1 << 63)


def _hilbert_transpose(coordinates: Sequence[np.ndarray]) -> list[np.ndarray]:
    x = [coordinate.copy() for coordinate in coordinates]
    for bit in range(63, 0, -1):
        q = np.uint64(1 << bit)
        p = q - np.uint64(1)
        for index in range(len(x)):
            inverted = (x[index] & q) != 0
            swap = np.where(inverted, np.uint64(0), (x[0] ^ x[index]) & p)
            x[0] ^= np.where(inverted, p, swap)
            x[index] ^= swap
    for index in range(1, len(x)):
        x[index] ^= x[index - 1]
    flip = np.zeros_like(x[0])
    for bit in range(63, 0, -1):
        q = np.uint64(1 << bit)
        flip ^= np.where((x[-1] & q) != 0, q - np.uint64(1), np.uint64(0))
    return [word ^ flip for word in x]


def _clustering_keys(batch: pa.Table, columns: Sequence[str], method: str) -> np.ndarray:
    coordinates = [_coordinate(batch.column(name)) for name in columns]
    dimensions = len(coordinates)
    if method == "hilbert":
        coordinates = _hilbert_transpose(coordinates)[::-1]
    keys = np.zeros((dimensions + 1, batch.num_rows), dtype=np.uint64)
    for bit in range(64):
        for dimension, coordinate in enumerate(coordinates):
            word, shift = divmod(bit * dimensions + dimension, 64)
            keys[dimensions - word] |= ((coordinate >> np.uint64(bit)) & np.uint64(1)) << np.uint64(shift)
    for name in columns:
        nulls = batch.column(name).is_null().to_numpy(zero_copy_only=False)
        keys[1:, nulls] = 0
        keys[0, nulls] = 1
    return keys


def _check_clustered(paths: Sequence[Path], columns: Sequence[str], method: str) -> None:
    previous = None
    for batch in _key_batches(paths, columns):
        keys = _clustering_keys(batch, columns, method)
        window = keys if previous is None else np.concatenate([previous, keys], axis=1)
        before, after = window[:, :-1], window[:, 1:]
        smaller = np.zeros(before.shape[1], dtype=bool)
        equal = np.ones(before.shape[1], dtype=bool)
        for left, right in zip(before, after, strict=True):
            smaller |= equal & (right < left)
            equal &= right == left
        if smaller.any():
            raise InvalidLayout(f"rows are not in {method} order of {list(columns)}: {paths[0].name}")
        previous = window[:, -1:]


def _check_order(case: Case, paths: Sequence[Path]) -> None:
    if case.cluster:
        _check_clustered(paths, case.cluster, case.mode)
    elif case.partition:
        directories: dict[Path, list[Path]] = {}
        for path in paths:
            directories.setdefault(path.parent, []).append(path)
        for files in directories.values():
            _check_sorted(files, case.sort)
    else:
        _check_sorted(paths, case.sort)


def _validate_pair(
    case: Case, plain_data: Path, organized_data: Path, columns: Mapping[str, Sequence[str]], scratch: Path
) -> dict[str, Any]:
    plain_manifest, plain = _output_files(plain_data.resolve())
    organized_manifest, organized = _output_files(organized_data.resolve())
    if plain.keys() != organized.keys() or case.table not in plain or not plain.keys() <= columns.keys():
        raise ContentMismatch(f"table inventory differs from the schema: {sorted(plain)} and {sorted(organized)}")
    organization = organized_manifest.extra_fields.get("data_organization") or {}
    if plain_manifest.extra_fields.get("data_organization") or set(organization.get("tables", {})) != {case.table}:
        raise InvalidLayout("only the organized arm may organize exactly the committed table")
    for key in ("native_seed", "native_options"):
        if plain_manifest.extra_fields.get(key) != organized_manifest.extra_fields.get(key):
            raise ContentMismatch(f"the arms used different {key}")
    for table in plain:
        for path, entry in plain[table]:
            _check_footer(path, entry, None)
        for path, entry in organized[table]:
            _check_footer(path, entry, case.layout_spec() if table == case.table else None)
    plain_paths = {table: [path for path, _ in files] for table, files in plain.items()}
    organized_paths = {table: [path for path, _ in files] for table, files in organized.items()}
    _check_schemas(case, plain_paths, organized_paths, columns)
    counts = _check_content(case, plain_paths, organized_paths, scratch)
    _check_order(case, organized_paths[case.table])
    return {"table_rows": counts, "organized_files": len(organized_paths[case.table])}


def _digests(data: Path) -> dict[str, str]:
    digests = {}
    for path in sorted(data.rglob("*")):
        if not path.is_file():
            continue
        name = path.relative_to(data).as_posix()
        if name == MANIFEST_FILENAME:
            manifest = json.loads(path.read_text(encoding="utf-8"))
            manifest.pop("created_at", None)
            digests[name] = hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()
        else:
            with path.open("rb") as stream:
                digests[name] = hashlib.file_digest(stream, "sha256").hexdigest()
    return digests


def _match_digests(reference: Mapping[str, Mapping[str, Any]], pair: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    differences = []
    for arm in ARMS:
        expected, actual = reference[arm]["sha256"], pair[arm]["sha256"]
        differences += [
            f"{arm}/{name}"
            for name in sorted(expected.keys() | actual.keys())
            if expected.get(name) != actual.get(name)
        ]
    result = {"method": "sha256", "validated_repetition": reference["organized"]["repetition"]}
    if differences:
        result["content_mismatch"] = f"files differ from the validated sample: {', '.join(differences)}"
    return result


def _validation(
    case: Case, plain_data: Path, organized_data: Path, columns: Mapping[str, Sequence[str]], scratch: Path
) -> dict[str, Any]:
    import duckdb

    start = mono_time()
    try:
        result = _validate_pair(case, plain_data, organized_data, columns, scratch)
    except ContentMismatch as exc:
        result = {"content_mismatch": str(exc)}
    except InvalidLayout as exc:
        result = {"invalid_layout": str(exc)}
    except (OSError, ValueError, KeyError, MemoryError, duckdb.Error, pa.ArrowException) as exc:
        return {"failure": "crash", "detail": f"validation failed: {type(exc).__name__}: {exc}"}
    evidence = {"method": "full", "memory_limit_mib": _validation_memory_mib(), "spill_directory": str(scratch)}
    return {"validation": result | evidence | {"seconds": elapsed_seconds(start)}}


def _validate_request(request: Path, response: Path) -> None:
    arguments = json.loads(request.read_text(encoding="utf-8"))
    result = _validation(
        CASES[arguments["case"]],
        Path(arguments["plain"]),
        Path(arguments["organized"]),
        arguments["columns"],
        Path(arguments["spill"]),
    )
    response.write_text(json.dumps(result), encoding="utf-8")


def _bounded_validation(
    case_name: str,
    plain: Path,
    organized: Path,
    columns: Mapping[str, Sequence[str]],
    workspace: Path,
    timeout: float,
) -> dict[str, Any]:
    workspace.mkdir()
    request, response, log_path = (workspace / name for name in ("request.json", "response.json", "validation.log"))
    arguments = {"case": case_name, "plain": str(plain), "organized": str(organized), "columns": columns}
    request.write_text(json.dumps(arguments | {"spill": str(workspace / "spill")}), encoding="utf-8")
    with (
        log_path.open("w") as log,
        _managed_worker(
            [
                sys.executable,
                "-m",
                "_project.scripts.measure_datagen_organized",
                "_validate",
                str(request),
                str(response),
            ],
            cwd=REPO,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        ) as process,
    ):
        peak_spill = 0
        started = mono_time()
        timed_out = False
        while process.poll() is None and not timed_out:
            peak_spill = max(peak_spill, _tree_bytes(workspace / "spill"))
            timed_out = elapsed_seconds(started) >= timeout
            if not timed_out:
                time.sleep(SCRATCH_INTERVAL_S if timeout > SCRATCH_INTERVAL_S else timeout)
    spill = {"peak_validation_spill_bytes": peak_spill}
    if timed_out:
        return {"failure": "timeout", "detail": f"validation exceeded {timeout:g} s"} | spill
    if process.returncode:
        tail = log_path.read_text(encoding="utf-8", errors="replace")[-2048:].strip()
        return {"failure": "crash", "detail": f"validation exit {process.returncode}: {tail}"} | spill
    return json.loads(response.read_text(encoding="utf-8")) | spill


def _parquet_paths(root: Path) -> Iterator[Path]:
    return (path for path in root.rglob("*") if path.name.lower().endswith(".parquet"))


def _tree_rss(root: psutil.Process) -> int:
    try:
        processes = [root, *root.children(recursive=True)]
    except psutil.NoSuchProcess:
        return 0
    rss = 0
    for worker in processes:
        try:
            rss += worker.memory_info().rss
        except psutil.NoSuchProcess:
            continue
    return rss


def _observe(
    workdir: Path,
    timeout: float,
    root: psutil.Process,
    completion: socket.socket | None = None,
    start: float | None = None,
    tick: Callable[[], None] | None = None,
) -> tuple[int, str | None]:
    if start is None:
        start = mono_time()
    started, ended = workdir / WORK_START, workdir / WORK_END
    peak = 0
    while True:
        if started.exists() and not ended.exists():
            rss = _tree_rss(root)
            if not ended.exists():
                peak = max(peak, rss)
            if tick is not None:
                tick()
        finished = root.status() == psutil.STATUS_ZOMBIE
        remaining = timeout - elapsed_seconds(start)
        if completion is not None:
            wait = 0 if finished else max(0, min(RSS_INTERVAL_S, remaining))
            if select.select([completion], [], [], wait)[0]:
                try:
                    completed = float(completion.recv(64))
                except ValueError:
                    return peak, "invalid worker completion timestamp"
                if not math.isfinite(completed) or completed < start or completed > mono_time():
                    return peak, "invalid worker completion timestamp"
                if elapsed_seconds(start, completed) <= timeout:
                    return peak, None
                return peak, f"timed out after {timeout:g} s"
        if remaining <= 0:
            return peak, f"timed out after {timeout:g} s"
        if finished:
            return peak, "missing worker completion timestamp" if completion is not None else None
        if completion is None:
            time.sleep(min(RSS_INTERVAL_S, remaining))


@contextmanager
def _managed_worker(command: list[str], **kwargs: Any) -> Iterator[subprocess.Popen]:
    pending = []
    previous = {}
    process = None
    try:
        try:
            for name in ("SIGINT", "SIGTERM", "SIGHUP"):
                sig = getattr(signal, name, None)
                if sig is not None and signal.getsignal(sig) != signal.SIG_IGN:
                    previous[sig] = signal.signal(sig, lambda signum, frame: pending.append(signum))
            process = subprocess.Popen(command, **kwargs)
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
        if pending:
            _terminate(pending[0], None)
        yield process
    finally:
        if process is not None:
            kill_process_group(process)
            process.wait()


def _tree_bytes(root: Path) -> int:
    total = 0
    for directory, _, names in os.walk(root):
        for name in names:
            try:
                info = os.lstat(os.path.join(directory, name))
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode):
                total += info.st_size
    return total


def _stale_outputs(root: Path, data: Path) -> list[str]:
    started = (root / WORK_START).stat().st_mtime_ns
    return sorted(
        str(path.relative_to(data))
        for path in [data / MANIFEST_FILENAME, *_parquet_paths(data)]
        if path.stat().st_mtime_ns < started
    )


def _sample(
    case: str,
    scale: float,
    root: Path,
    arm: str,
    timeout: float,
    repetition: int,
    cache: Path,
    wheel_root: Path | None = None,
    *,
    warm: bool = False,
) -> dict[str, Any]:
    root.mkdir()
    command = [
        sys.executable,
        *(["-s"] if wheel_root else []),
        "-m",
        "_project.scripts.measure_datagen_organized",
        "_worker",
        case,
        str(scale),
        str(root),
        arm,
    ]
    sample: dict[str, Any] = {
        "arm": arm,
        "repetition": repetition,
        "command": command,
        "clock": "benchbox.utils.clock.mono_time",
        "loadavg_start": os.getloadavg(),
        "free_disk_before_bytes": shutil.disk_usage(root).free,
        "entries_before_run": len(os.listdir(root)),
    }
    scratch_peak = 0
    scratch_read = -math.inf

    def measure_scratch() -> None:
        nonlocal scratch_peak, scratch_read
        if elapsed_seconds(scratch_read) >= SCRATCH_INTERVAL_S:
            scratch_peak = max(scratch_peak, _tree_bytes(root))
            scratch_read = mono_time()

    log_path = root / "worker.log"
    start = mono_time()
    reader, writer = socket.socketpair(type=socket.SOCK_DGRAM)
    with (
        reader,
        writer,
        log_path.open("w") as log,
        _managed_worker(
            [*command, str(writer.fileno())],
            pass_fds=(writer.fileno(),),
            cwd=REPO,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env=_worker_env(qualified=wheel_root is not None)
            | {
                "PYTHONDONTWRITEBYTECODE": "" if warm else "1",
                **(
                    {
                        "PYTHONNOUSERSITE": "1",
                        "PYTHONSAFEPATH": "1",
                        "PYTHONPATH": os.pathsep.join((str(wheel_root), str(REPO))),
                    }
                    if wheel_root
                    else {}
                ),
                "PYTHONPYCACHEPREFIX": str(cache),
                "TMPDIR": str(root),
                "TEMP": str(root),
                "TMP": str(root),
            },
        ) as process,
    ):
        peak, failure = _observe(root, timeout, psutil.Process(process.pid), reader, start, measure_scratch)
        if failure is None:
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                failure = "worker did not shut down after completion"
    if failure is None and process.returncode:
        failure = f"exit {process.returncode}"
    sample.update(
        worker_returncode=process.returncode,
        subprocess_wall_s=elapsed_seconds(start),
        sampled_tree_peak_rss_mib=peak / MIB if peak else None,
        peak_scratch_bytes=max(scratch_peak, _tree_bytes(root)),
        free_disk_after_bytes=shutil.disk_usage(root).free,
        loadavg_end=os.getloadavg(),
    )
    if failure:
        with log_path.open("rb") as log:
            log.seek(max(0, log_path.stat().st_size - 2048))
            tail = log.read().decode(errors="replace").strip()
        sample.update(failure="timeout" if failure.startswith("timed out") else "crash", detail=f"{failure}: {tail}")
        return sample
    try:
        receipt = json.loads((root / "receipt.json").read_text(encoding="utf-8"))
        sample.update(receipt)
        sample["peak_rss_mib"] = max(sample["sampled_tree_peak_rss_mib"] or 0, receipt["worker_peak_rss_mib"])
        if stale := _stale_outputs(root, root / receipt["data"]):
            sample.update(failure="missing sample", detail=f"output predates the run: {stale}")
    except (OSError, ValueError, KeyError) as exc:
        sample.update(failure="crash", detail=f"unreadable worker result: {exc}")
    return sample


def _positive(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0


def judge(samples: Sequence[Mapping[str, Any]], budget: Sequence[float] | None, runs: int) -> tuple[str, str]:
    keys = sorted((sample["arm"], sample["repetition"]) for sample in samples)
    if keys != sorted((arm, repetition) for arm in ARMS for repetition in range(runs)):
        return "missing sample", f"expected {runs} samples in each arm, got {keys}"
    for verdict in ("timeout", "crash", "missing sample"):
        if details := [sample["detail"] for sample in samples if sample.get("failure") == verdict]:
            return verdict, details[0]
    for sample in samples:
        if not all(_positive(sample.get(key)) for key in ("wall_s", "peak_rss_mib")):
            return (
                "missing sample",
                f"{sample['arm']} sample {sample['repetition']} lacks a finite positive wall time or peak RSS",
            )
    organized = [sample for sample in samples if sample["arm"] == "organized"]
    if any("validation" not in sample for sample in organized):
        return "missing sample", "an organized sample was not validated"
    for verdict, key in (("content mismatch", "content_mismatch"), ("invalid layout", "invalid_layout")):
        if details := [sample["validation"][key] for sample in organized if key in sample["validation"]]:
            return verdict, details[0]
    if budget is None:
        return "missing budget", "no budget applies to this run"
    if len(budget) != 2 or not all(_positive(limit) for limit in budget):
        return "invalid budget", f"budget is not two positive numbers: {budget}"
    wall_limit, rss_limit = budget
    peak = max(sample["peak_rss_mib"] for sample in organized)
    if peak > rss_limit:
        return "memory", f"peak RSS {peak:.0f} MiB exceeds {rss_limit} MiB"
    wall = statistics.median(sample["wall_s"] for sample in organized)
    if wall > wall_limit:
        return "wall", f"median wall {wall:.2f} s exceeds {wall_limit} s"
    return "pass", f"median wall {wall:.2f} s and peak RSS {peak:.0f} MiB are within budget"


def _diagnostics(samples: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    summaries = {}
    for arm in ARMS:
        measured = [s for s in samples if s["arm"] == arm and "failure" not in s and "wall_s" in s]
        if measured:
            summaries[arm] = {
                "median_wall_s": statistics.median(s["wall_s"] for s in measured),
                "max_peak_rss_mib": max(s["peak_rss_mib"] for s in measured),
            }
    ratios = None
    if len(summaries) == len(ARMS):
        plain, organized = (summaries[arm] for arm in ARMS)
        ratios = {key: organized[key] / plain[key] for key in plain}
    return {
        "summaries": summaries,
        "organized_to_plain": ratios,
        "execution_order": [s["arm"] for s in samples],
    }


def _affinity_reason(samples: Sequence[Mapping[str, Any]]) -> str | None:
    for sample in samples:
        scope = sample.get("cpu_scope")
        if scope is None:
            continue
        affinity, capacity = scope["affinity"], scope.get("cpu_capacity")
        if (
            affinity is None
            or len(set(affinity)) != STANDARD_LINUX_VCPUS
            or not capacity
            or capacity < STANDARD_LINUX_VCPUS
        ):
            return f"CPU affinity or quota does not span the standard {STANDARD_LINUX_VCPUS} vCPUs"
    return None


def _warm(case_name: str, timeout: float, cache: Path, wheel_root: Path | None, workdir: Path) -> list[dict[str, str]]:
    with tempfile.TemporaryDirectory(prefix=f"warm-{case_name}-", dir=workdir) as directory:
        samples = [
            _sample(case_name, WARMUP_SCALE, Path(directory) / arm, arm, timeout, 0, cache, wheel_root, warm=True)
            for arm in ARMS
        ]
    return [
        {"case": case_name, "arm": sample["arm"], "detail": sample["detail"]}
        for sample in samples
        if "failure" in sample
    ]


def _run_cell(
    case_name: str,
    scale: float,
    args: argparse.Namespace,
    wheel: Mapping[str, str] | None,
    workdir: Path,
    cache: Path,
    samples: list[dict[str, Any]],
    evidence: Mapping[str, Any],
    save: Callable[[], None],
) -> None:
    wheel_root = Path(wheel["module"]).parent.parent if wheel else None
    validated = None
    for repetition in range(args.runs):
        with tempfile.TemporaryDirectory(prefix=f"{case_name}-", dir=workdir) as directory:
            pair = {}
            columns = {}
            for arm in ARMS if repetition % 2 == 0 else ARMS[::-1]:
                sample = _sample(
                    case_name, scale, Path(directory) / arm, arm, args.timeout, repetition, cache, wheel_root
                )
                if wheel and "failure" not in sample:
                    if (sample["backend_version"], sample["backend_module"]) != (wheel["version"], wheel["module"]):
                        sample.update(failure="crash", detail="worker did not import the verified released wheel")
                columns[arm] = sample.pop("columns", None)
                sample["evidence"] = {**evidence, "workers": sample.get("cpu_scope", {}).get("available_cpus")}
                if "failure" not in sample:
                    sample["sha256"] = _digests(Path(directory) / arm / sample["data"])
                pair[arm] = sample
                samples.append(sample)
                save()
            if not any("failure" in sample for sample in pair.values()):
                if validated:
                    pair["organized"]["validation"] = _match_digests(validated, pair)
                else:
                    plain, organized = (Path(directory) / arm / pair[arm]["data"] for arm in ARMS)
                    pair["organized"].update(
                        _bounded_validation(
                            case_name,
                            plain,
                            organized,
                            columns["organized"],
                            Path(directory) / "validation",
                            args.validation_timeout,
                        )
                    )
                    validation = pair["organized"].get("validation")
                    if validation and not {"content_mismatch", "invalid_layout"} & validation.keys():
                        validated = pair
                save()


def _host_key(system: str, machine: str) -> str | None:
    return {("darwin", "arm64"): "macos-arm64", ("linux", "x86_64"): "linux-x86_64"}.get((system, machine))


def _budget_host(system: str, machine: str, environ: Mapping[str, str], load_5m: float, has_lock: bool) -> bool:
    if (system, machine) == ("darwin", "arm64"):
        return has_lock and load_5m < 3
    return (
        (system, machine) == ("linux", "x86_64")
        and environ.get("GITHUB_ACTIONS") == "true"
        and environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
        and environ.get("GITHUB_REPOSITORY", "").casefold() == "benchbox-dev/benchbox"
        and environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
        and environ.get("RUNNER_ARCH") == "X64"
        and environ.get("ImageOS", "").startswith("ubuntu")
        and bool(environ.get("ImageVersion"))
    )


def _standard_runner(jobs: list[dict[str, Any]], runner: str, head: str) -> bool:
    return any(
        job["runner_name"] == runner
        and job["head_sha"] == head
        and job["status"] == "in_progress"
        and job["labels"] == ["ubuntu-latest"]
        for job in jobs
    )


def _git_probe(*args: str) -> bytes:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    return subprocess.check_output(["git", "-C", str(REPO), *args], env=env)


def _git(*args: str) -> bytes:
    if Path(_git_probe("rev-parse", "--show-toplevel").decode().strip()).resolve() != REPO.resolve():
        raise ValueError("Git probes do not resolve to the measured checkout")
    return _git_probe(*args)


def _checkout_head() -> str:
    return _git("rev-parse", "HEAD").decode().strip()


def _checkout_dirty() -> bool:
    if _git("-c", "core.fsmonitor=false", "status", "--porcelain"):
        return True
    tracked = _git("ls-files", "-v", "-z")
    if any(entry and not entry.startswith(b"H ") for entry in tracked.split(b"\0")):
        return True
    paths = _git("ls-files", "-z", "--others", "--", "benchbox", "_project", "scripts", ":(top,glob)*")
    return any(
        name.endswith((b".py", b".pyc", b".so", b".pyd")) and not (name.endswith(b".pyc") and b"/__pycache__/" in name)
        for name in paths.split(b"\0")
    )


def _require_qualified_checkout(head: str) -> None:
    if _checkout_head() != head or _checkout_dirty():
        raise ValueError("budget qualification requires an unchanged clean checkout")
    if sys.platform == "linux":
        run = int(os.environ["GITHUB_RUN_ID"])
        attempt = int(os.environ["GITHUB_RUN_ATTEMPT"])
        endpoint = f"repos/BenchBox-dev/benchbox/actions/runs/{run}/attempts/{attempt}"
        metadata = json.loads(subprocess.check_output(["gh", "api", endpoint]))
        if (
            metadata.get("event") != "workflow_dispatch"
            or metadata.get("head_sha") != head
            or metadata.get("path") != ".github/workflows/organized-datagen-budgets.yml"
        ):
            raise ValueError("budget qualification requires an approved organized datagen workflow dispatch")
        jobs = json.loads(subprocess.check_output(["gh", "api", f"{endpoint}/jobs?per_page=100"]))["jobs"]
        if not _standard_runner(jobs, os.environ["RUNNER_NAME"], head):
            raise ValueError("budget qualification requires the standard ubuntu-latest runner for this commit")


def _owns_host_lock() -> bool:
    if sys.platform != "darwin" or not os.environ.get(OWNER_ENV):
        return False
    try:
        return _inherits_lock(default_lock_path(), os.environ)
    except LockOwnershipError:
        return False


def _verified_wheel(path: Path, destination: Path) -> dict[str, str]:
    lock = tomllib.loads((REPO / "uv.lock").read_text(encoding="utf-8"))
    (pin,) = (entry for entry in lock["package"] if entry["name"] == "benchbox-datagen")
    archive = path.read_bytes()
    digest = hashlib.sha256(archive).hexdigest()
    if pin["source"] != {"registry": "https://pypi.org/simple"} or not any(
        entry["url"].endswith(f"/{path.name}") and entry["hash"] == f"sha256:{digest}" for entry in pin["wheels"]
    ):
        raise ValueError("wheel archive does not match the released benchbox-datagen pin in uv.lock")
    dist = importlib.metadata.distribution("benchbox-datagen")
    spec = importlib.util.find_spec("benchbox_datagen")
    origin = Path(dist.locate_file("benchbox_datagen/__init__.py")).resolve()
    if dist.version != pin["version"] or spec is None or not spec.origin or Path(spec.origin).resolve() != origin:
        raise ValueError("imported benchbox-datagen is not the pinned installed distribution")
    with ZipFile(io.BytesIO(archive)) as wheel:
        files = {name for name in wheel.namelist() if name.startswith("benchbox_datagen/") and not name.endswith("/")}
        installed = {
            file.relative_to(origin.parent.parent).as_posix()
            for file in origin.parent.rglob("*")
            if file.is_file() and "__pycache__" not in file.parts
        }
        if files != installed:
            raise ValueError("installed benchbox-datagen file inventory differs from the pinned wheel")
        for name in files:
            with wheel.open(name) as original, Path(dist.locate_file(name)).open("rb") as actual:
                if hashlib.file_digest(actual, "sha256").digest() != hashlib.file_digest(original, "sha256").digest():
                    raise ValueError(f"installed benchbox-datagen file differs from the pinned wheel: {name}")
        wheel.extractall(destination, members=files)
    module = destination / "benchbox_datagen" / "__init__.py"
    return {"archive": path.name, "sha256": digest, "version": dist.version, "module": str(module.resolve())}


def _cpu_model() -> str:
    if sys.platform == "linux":
        for line in Path("/proc/cpuinfo").read_text(encoding="utf-8").splitlines():
            key, _, value = line.partition(":")
            if key.strip() == "model name":
                return value.strip()
    if sys.platform == "darwin":
        return subprocess.check_output(["sysctl", "-n", "machdep.cpu.brand_string"], text=True).strip()
    return platform.processor()


def _storage_provenance(path: Path, system: str) -> dict[str, Any]:
    try:
        if system == "linux":
            result = subprocess.check_output(
                ["findmnt", "--json", "--target", str(path), "--output", "ID,TARGET,SOURCE,FSTYPE,MAJ:MIN"]
            )
            (mount,) = json.loads(result)["filesystems"]
            return mount
        if system == "darwin":
            data = Path("/System/Volumes/Data")
            for volume in psutil.disk_partitions(all=True):
                if volume.mountpoint == str(data):
                    return {
                        "target": volume.mountpoint,
                        "source": volume.device,
                        "fstype": volume.fstype,
                        "system_data_volume": path.stat().st_dev == data.stat().st_dev,
                    }
    except (OSError, subprocess.CalledProcessError, ValueError) as exc:
        return {"error": str(exc)}
    return {"error": f"storage probe unavailable on {system}"}


def _approved_scratch(storage: Mapping[str, Any], system: str, runner_temp_storage: Mapping[str, Any]) -> bool:
    if system == "darwin":
        return storage.get("fstype") == "apfs" and storage.get("system_data_volume") is True
    if system == "linux":
        source = storage.get("source", "")
        device = storage.get("maj:min", "0:0")
        mount_id = storage.get("id")
        return (
            mount_id is not None
            and mount_id == runner_temp_storage.get("id")
            and storage.get("fstype") in {"ext4", "xfs"}
            and source.startswith("/dev/")
            and not source.startswith(("/dev/loop", "/dev/zram", "/dev/ram"))
            and not device.startswith("0:")
        )
    return False


def _host_cpu_count() -> int | None:
    return os.cpu_count()


def _parse_args() -> tuple[argparse.ArgumentParser, argparse.Namespace]:
    parser = argparse.ArgumentParser(
        description="Compare native plain and native organized Parquet and judge the organized arm against "
        f"{ORGANIZED_FACTOR}x the plain Parquet budgets of docs/internal/adr/adr-benchbox-datagen.md."
    )
    parser.add_argument("--case", action="append", choices=sorted(CASES))
    parser.add_argument("--workdir", required=True, type=Path)
    parser.add_argument(
        "--report", required=True, type=Path, help="JSON report, replaced atomically after every sample and cell."
    )
    parser.add_argument("--scales", type=float, nargs="+", default=[1.0])
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--timeout", type=float, default=1800.0, help="Limit for each worker, in seconds.")
    parser.add_argument(
        "--validation-timeout", type=float, default=2400.0, help="Limit for validating one pair of arms, in seconds."
    )
    parser.add_argument(
        "--released-wheel",
        type=Path,
        help="Certify SF 1/10 with this pinned wheel. Without it the run is diagnostic and never passes.",
    )
    args = parser.parse_args()
    if not all(_positive(n) for n in [args.timeout, args.validation_timeout, *args.scales]) or args.runs < 1:
        parser.error("scales, timeout and runs must be finite and positive")
    if args.released_wheel is not None and (args.runs < 3 or not set(args.scales) <= set(SCALES)):
        parser.error("certification requires SF 1 or 10 and at least three paired runs")
    args.case = args.case or sorted(CASES)
    if args.report.exists():
        parser.error(f"the report already exists: {args.report}")
    if any(path.resolve().is_relative_to(REPO) for path in (args.report, args.workdir)):
        parser.error("the report and workdir must be outside the checkout")
    if os.name != "posix":
        parser.error("the comparison requires POSIX process groups")
    return parser, args


def main() -> int:
    parser, args = _parse_args()
    with tempfile.TemporaryDirectory(prefix="organized-wheel-") as wheel_root:
        return _run_measurement(parser, args, Path(wheel_root))


def _qualification_reason(
    storage: Mapping[str, Any], runner_storage: Mapping[str, Any], host_cpus: int | None
) -> str | None:
    if not _approved_scratch(storage, sys.platform, runner_storage):
        return "workdir is not on the approved local scratch filesystem"
    if sys.platform == "linux" and host_cpus != STANDARD_LINUX_VCPUS:
        return "host CPU count does not match the standard ubuntu-latest runner"
    return None


def _qualified_wheel(
    parser: argparse.ArgumentParser, args: argparse.Namespace, wheel_root: Path, load_5m: float, head: str
) -> dict[str, str] | None:
    if args.released_wheel is None:
        return None
    if not _budget_host(sys.platform, platform.machine(), os.environ, load_5m, _owns_host_lock()):
        parser.error(
            "budget qualification requires quiet macOS arm64 under make heavy-run or "
            "the GitHub-hosted Ubuntu x86_64 workflow_dispatch runner"
        )
    try:
        _require_qualified_checkout(head)
        return _verified_wheel(args.released_wheel, wheel_root)
    except (BadZipFile, KeyError, OSError, ValueError, subprocess.CalledProcessError) as exc:
        parser.error(str(exc))


def _host_context(
    args: argparse.Namespace, certify: bool, initial_load: Sequence[float]
) -> tuple[Path, dict[str, Any], str | None]:
    args.workdir.mkdir(parents=True, exist_ok=True)
    workdir = args.workdir.resolve()
    storage = _storage_provenance(workdir, sys.platform)
    runner_temp = os.environ.get("RUNNER_TEMP")
    runner_storage = (
        _storage_provenance(Path(runner_temp).resolve(), sys.platform)
        if certify and sys.platform == "linux" and runner_temp
        else {}
    )
    host_cpus = _host_cpu_count()
    qualification_reason = (
        _qualification_reason(storage, runner_storage, host_cpus) if certify else "no released wheel was supplied"
    )
    host = {
        "key": _host_key(sys.platform, platform.machine()),
        "hostname": platform.node(),
        "platform": platform.platform(),
        "cpu_model": _cpu_model(),
        "cpus": host_cpus,
        "loadavg_start": initial_load,
        "free_disk_bytes": shutil.disk_usage(workdir).free,
        "storage": {"workdir": str(workdir), **storage},
        "python": platform.python_version(),
        "github": {
            key: os.environ.get(key)
            for key in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_JOB", "RUNNER_NAME", "ImageVersion")
        },
    }
    return workdir, host, qualification_reason


def _new_report(
    args: argparse.Namespace,
    wheel: Mapping[str, str] | None,
    head: str,
    host: Mapping[str, Any],
    qualification_reason: str | None,
) -> dict[str, Any]:
    wheel_identity = (
        {key: wheel[key] for key in ("archive", "sha256", "version")}
        if wheel
        else {"version": importlib.metadata.version("benchbox-datagen"), "sha256": None}
    )
    evidence = {
        "wheel": wheel_identity,
        "source_revision": head,
        "source_dirty": _checkout_dirty(),
        "hostname": host["hostname"],
        "cpu_model": host["cpu_model"],
    }
    return {
        "command": [sys.executable, "-m", "_project.scripts.measure_datagen_organized", *sys.argv[1:]],
        "started_at": datetime.now(timezone.utc).isoformat(),
        "host": host,
        "evidence": evidence,
        "limitations": [
            CODEC_NOTE,
            BYTECODE_NOTE,
            *(d.describe(CASES[name].table) for name in args.case for d in CASES[name].differences),
        ],
        "settings": {
            "codec": CODEC,
            "row_group_rows": PARQUET_ROW_GROUP_ROWS,
            "runs": args.runs,
            "worker_timeout_s": args.timeout,
            "validation_timeout_s": args.validation_timeout,
            "validation_memory_limit_mib": _validation_memory_mib(),
            "cleared_thread_env": THREAD_ENV,
            "budget_basis": f"{ORGANIZED_FACTOR}x the plain Parquet budgets of "
            "docs/internal/adr/adr-benchbox-datagen.md: median wall time and every sample's peak RSS.",
            "rss_accounting": "The larger of the worker OS high-water mark at work completion and the process-tree "
            "peak sampled every 20 ms during the work window.",
            "diagnostic_reason": qualification_reason,
        },
        "complete": False,
        "ok": False,
        "run_failures": [],
        "warmup_failures": [],
        "results": [_pending_result(name, scale, host["key"]) for name in args.case for scale in args.scales],
    }


def _measure_cells(
    args: argparse.Namespace,
    report: dict[str, Any],
    wheel: Mapping[str, str] | None,
    workdir: Path,
    head: str,
    save: Callable[[], None],
) -> None:
    wheel_root = Path(wheel["module"]).parent.parent if wheel else None
    with tempfile.TemporaryDirectory(prefix="pycache-", dir=workdir) as cache_directory:
        cache = Path(cache_directory)
        warmed = set()
        for result in report["results"]:
            case_name, scale, samples = result["case"], result["scale"], result["samples"]
            if case_name not in warmed:
                report["warmup_failures"] += _warm(case_name, args.timeout, cache, wheel_root, workdir)
                warmed.add(case_name)
            _run_cell(case_name, scale, args, wheel, workdir, cache, samples, report["evidence"], save)
            _judge_cell(result, args.runs, report["settings"]["diagnostic_reason"], report["host"]["key"])
            if wheel:
                _recheck_checkout(report, head, f"{case_name} SF {scale:g}")
            save()
            print(f"{case_name} SF {scale:g}: {result['verdict']}: {result['detail']}", flush=True)


def _judge_cell(result: dict[str, Any], runs: int, qualification_reason: str | None, host_key: str | None) -> None:
    samples = result["samples"]
    reason = qualification_reason or (_affinity_reason(samples) if sys.platform == "linux" else None)
    budget = None if reason else organized_budget(result["case"], result["scale"], host_key)
    verdict, detail = judge(samples, budget, runs)
    result.update(
        organized_budget=budget,
        verdict=verdict,
        detail=reason if reason and verdict == "missing budget" else detail,
        **_diagnostics(samples),
    )


def _recheck_checkout(report: dict[str, Any], head: str, cell: str) -> None:
    try:
        _require_qualified_checkout(head)
    except (KeyError, OSError, ValueError, subprocess.CalledProcessError) as exc:
        report["run_failures"].append(f"checkout check after {cell} failed: {exc}")
    if report["run_failures"]:
        _block_passes(report["results"], report["run_failures"][0])


def _run_measurement(parser: argparse.ArgumentParser, args: argparse.Namespace, wheel_root: Path) -> int:
    certify = args.released_wheel is not None
    if certify and "ARROW_DEFAULT_MEMORY_POOL" in os.environ:
        parser.error("budget qualification requires the default allocator; unset ARROW_DEFAULT_MEMORY_POOL")
    initial_load = os.getloadavg()
    head = _checkout_head()
    wheel = _qualified_wheel(parser, args, wheel_root, initial_load[1], head)
    workdir, host, qualification_reason = _host_context(args, certify, initial_load)
    report = _new_report(args, wheel, head, host, qualification_reason)
    report_path = args.report.resolve()
    report_path.parent.mkdir(parents=True, exist_ok=True)

    def save() -> None:
        _write_report(report_path, report)

    save()
    _measure_cells(args, report, wheel, workdir, head, save)
    report["complete"] = True
    report["ok"] = all(result["verdict"] == "pass" for result in report["results"])
    save()
    return 0 if report["ok"] else 1


def _pending_result(case_name: str, scale: float, host_key: str | None) -> dict[str, Any]:
    case = CASES[case_name]
    return {
        "case": case_name,
        "scale": scale,
        "table": case.table,
        "layout": {"mode": case.mode, "spec": case.layout_spec()},
        "plain_budget": PLAIN_BUDGETS[case_name].get(host_key or "", {}).get(scale),
        "organized_budget": None,
        "verdict": "missing sample",
        "detail": "cell not finished",
        "samples": [],
    }


def _block_passes(results: Sequence[dict[str, Any]], failure: str) -> None:
    for result in results:
        if result["verdict"] == "pass":
            result.update(verdict="missing budget", detail=f"run disqualified: {failure}")


def _write_report(path: Path, report: Mapping[str, Any]) -> None:
    staged = path.with_name(path.name + ".tmp")
    staged.write_text(json.dumps(report, indent=2), encoding="utf-8")
    os.replace(staged, path)


def _terminate(signum: int, frame: Any) -> None:
    raise SystemExit(128 + signum)


if __name__ == "__main__":
    if sys.argv[1:2] == ["_worker"]:
        _, _, case, scale, root, arm, fd = sys.argv
        with socket.socket(fileno=int(fd)) as completion:
            _measure(case, float(scale), Path(root), arm)
            completion.send(str(mono_time()).encode())
    elif sys.argv[1:2] == ["_validate"]:
        _validate_request(Path(sys.argv[2]), Path(sys.argv[3]))
    else:
        for name in ("SIGTERM", "SIGHUP"):
            if (sig := getattr(signal, name, None)) is not None and signal.getsignal(sig) != signal.SIG_IGN:
                signal.signal(sig, _terminate)
        sys.exit(main())
