from __future__ import annotations

import argparse
import base64
import csv as delimited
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
from collections.abc import Iterable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import replace
from datetime import time as wall_time, timedelta
from functools import partial
from itertools import islice
from pathlib import Path
from typing import Any
from zipfile import BadZipFile, ZipFile

import psutil
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.csv as csv
import pyarrow.parquet as pq

from benchbox.core.data_organization.config import DataOrganizationConfig, SortColumn, SortOrder
from benchbox.core.data_organization.sorting import SortedParquetWriter
from benchbox.core.manifest import ManifestV2, load_manifest, upgrade_v1_to_v2, write_manifest
from benchbox.core.runner.conversion import FormatConversionOrchestrator
from benchbox.core.runner.runner import get_table_schemas_from_benchmark
from benchbox.core.ssb.row_counts import ssb_specification_row_counts
from benchbox.utils.clock import elapsed_seconds, mono_time
from benchbox.utils.datagen_backend import NATIVE_BACKEND_NAME
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME
from benchbox.utils.datagen_version import _generator_binary_staleness
from benchbox.utils.format_converters import ConversionOptions
from benchbox.utils.format_converters.base import ArrowTypeMapper, normalize_schema_columns
from benchbox.utils.format_converters.parquet_converter import _row_groups
from benchbox.utils.host_lock import OWNER_ENV, LockOwnershipError, _inherits_lock, default_lock_path
from benchbox.utils.native_datagen import (
    DATA_ORGANIZATION_ENV,
    DELIMITED_EXTENSIONS,
    ORGANIZED_PARQUET_WRITER,
    PARQUET_ROW_GROUP_ROWS,
    PARQUET_WRITER_METADATA_KEY,
    bind_datagen_backend,
    write_native_tables,
)
from benchbox.utils.process_group import kill_process_group

CASES: dict[str, tuple[str, str, list[tuple[str, str]], dict]] = {
    "ssb": (
        "benchbox.core.ssb.benchmark:SSBBenchmark",
        "lineorder",
        [("lo_orderdate", "asc"), ("lo_orderkey", "asc")],
        {},
    ),
    "tpch_skew": (
        "benchbox.core.tpch_skew.benchmark:TPCHSkewBenchmark",
        "orders",
        [("o_orderdate", "asc"), ("o_orderkey", "asc")],
        {},
    ),
    "h2odb": ("benchbox.core.h2odb.benchmark:H2OBenchmark", "trips", [("pickup_datetime", "asc")], {}),
    "vector_search": (
        "benchbox.core.vector_search.benchmark:VectorSearchBenchmark",
        "vectors",
        [("category", "asc"), ("id", "asc")],
        {},
    ),
    "coffeeshop": (
        "benchbox.core.coffeeshop.benchmark:CoffeeShopBenchmark",
        "order_lines",
        [("order_time", "asc"), ("order_id", "asc")],
        {},
    ),
    "clickbench": (
        "benchbox.core.clickbench.benchmark:ClickBenchBenchmark",
        "hits",
        [("CounterID", "asc"), ("WatchID", "asc")],
        {},
    ),
    "joinorder_synthetic": (
        "benchbox.core.joinorder_synthetic.benchmark:JoinOrderSyntheticBenchmark",
        "title",
        [("production_year", "asc"), ("id", "asc")],
        {},
    ),
    "amplab": (
        "benchbox.core.amplab.benchmark:AMPLabBenchmark",
        "uservisits",
        [("visitDate", "asc"), ("sourceIP", "asc")],
        {},
    ),
    "tsbs_devops": (
        "benchbox.core.tsbs_devops.benchmark:TSBSDevOpsBenchmark",
        "cpu",
        [("time", "asc"), ("hostname", "asc")],
        {},
    ),
}

PLAIN_ROWS = {
    "tpch_skew": {1.0: (10.0, 1536), 10.0: (100.0, 2048)},
    "amplab": {1.0: (10.0, 512), 10.0: (100.0, 1024)},
    "joinorder_synthetic": {1.0: (10.0, 512), 10.0: (100.0, 1024)},
}
DEFAULT_PLAIN_ROWS = {1.0: (6.0, 512), 10.0: (60.0, 1024)}
ORGANIZED_FACTOR = 2


def organized_row(case: str, scale: float) -> tuple[float, int]:
    wall, rss = PLAIN_ROWS.get(case, DEFAULT_PLAIN_ROWS)[scale]
    return wall * ORGANIZED_FACTOR, rss * ORGANIZED_FACTOR


SEED = 42
THREAD_ENV = ("RAYON_NUM_THREADS", "RAYON_RS_NUM_CPUS", "OMP_NUM_THREADS", "OMP_THREAD_LIMIT", "ARROW_IO_THREADS")
MEMORY_CAP_ENV = "BENCHBOX_DATA_ORG_MAX_IN_MEMORY_BYTES"
RSS_INTERVAL_S = 0.02
STANDARD_LINUX_VCPUS = 4
WORK_START = "work-start"
WORK_END = "work-end"
REPO = Path(__file__).resolve().parents[2]
MIB = 1 << 20


def _budget(case: str, scale: float, group_rows: int, memory_cap: str | None) -> tuple[float, int] | None:
    if scale not in DEFAULT_PLAIN_ROWS or group_rows != PARQUET_ROW_GROUP_ROWS or memory_cap is not None:
        return None
    return organized_row(case, scale)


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


def _vector_batches(source: Path, schema: pa.Schema) -> Iterator[pa.RecordBatch]:
    index = schema.get_field_index("embedding")
    input_schema = schema.set(index, schema.field(index).with_type(pa.string()))
    with csv.open_csv(
        source,
        read_options=csv.ReadOptions(use_threads=False),
        parse_options=csv.ParseOptions(delimiter="|"),
        convert_options=csv.ConvertOptions(column_types=input_schema),
    ) as reader:
        if reader.schema.names != schema.names:
            raise ValueError("wrong vector CSV columns")
        for batch in reader:
            text = batch.column(index)
            bracketed = pc.and_(pc.starts_with(text, "["), pc.ends_with(text, "]"))
            if not pc.all(bracketed, skip_nulls=False).as_py():
                raise ValueError("invalid vector embedding")
            values = pc.split_pattern(pc.utf8_slice_codeunits(text, 1, -1), ",")
            array = pc.cast(values, schema.field(index).type)
            columns = batch.columns
            columns[index] = array
            yield pa.RecordBatch.from_arrays(columns, schema=schema)


def _write_typed_groups(batches: Iterator[pa.RecordBatch], output: Path, schema: pa.Schema, group_rows: int) -> None:
    with pq.ParquetWriter(output, schema, compression="none") as writer:
        for group in _row_groups(batches, schema, group_rows):
            writer.write_table(group, row_group_size=group_rows)
            del group
            pa.default_memory_pool().release_unused()


def _vector_parquet(source: Path, output: Path, schema: pa.Schema, group_rows: int) -> None:
    _write_typed_groups(_vector_batches(source, schema), output, schema, group_rows)


def _coffeeshop_parquet(source: Path, output: Path, schema: pa.Schema, group_rows: int) -> None:
    index = schema.get_field_index("order_time")
    input_schema = schema.set(index, schema.field(index).with_type(pa.time32("s")))
    with csv.open_csv(
        source,
        read_options=csv.ReadOptions(column_names=schema.names, use_threads=False),
        convert_options=csv.ConvertOptions(column_types=input_schema),
    ) as reader:
        _write_typed_groups((batch.cast(schema) for batch in reader), output, schema, group_rows)


def _validate_vector(array: pa.FixedSizeListArray, name: str) -> None:
    values = array.flatten()
    if array.null_count or values.null_count or pc.any(pc.invert(pc.is_finite(values))).as_py():
        raise ValueError(f"invalid vector values in {name}")


def _payload_fingerprint(batches: Iterable[pa.RecordBatch]) -> tuple[int, int]:
    rows = total = 0
    encode = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"), default=str).encode
    for batch in batches:
        for field, column in zip(batch.schema, batch.columns, strict=True):
            if pa.types.is_fixed_size_list(field.type):
                _validate_vector(column, field.name)
            elif pa.types.is_floating(field.type) and pc.any(pc.invert(pc.is_finite(column))).as_py():
                raise ValueError(f"non-finite value in {field.name}")
        for offset in range(0, batch.num_rows, 1024):
            columns = batch.slice(offset, 1024).columns
            for row in zip(*(column.to_pylist() for column in columns), strict=True):
                total += int.from_bytes(hashlib.sha256(encode(row).encode()).digest(), "big")
        rows += batch.num_rows
    return rows, total % (1 << 256)


def _legacy_batches(
    case: str, table: str, data: Path, manifest: ManifestV2, schema: pa.Schema
) -> Iterator[pa.RecordBatch]:
    (entries,) = manifest.tables[table].formats.values()
    for entry in entries:
        path = _source(data, entry.path)
        metadata = manifest.extra_fields | entry.metadata
        delimiter = metadata.get("csv_delimiter", "|" if path.suffix == ".tbl" else ",")
        null = metadata.get("csv_null_marker", "")
        with path.open(encoding="utf-8", newline="") as stream:
            quote = metadata.get("csv_quote", None if path.suffix == ".tbl" else '"')
            records = delimited.reader(stream, delimiter=delimiter, quotechar=quote, strict=True)
            if metadata.get("csv_has_header") and next(records, None) != schema.names:
                raise ValueError(f"wrong header for {table}")
            while rows := list(islice(records, 1024)):
                for row in rows:
                    if path.suffix == ".tbl" and len(row) == len(schema) + 1 and row[-1] == "":
                        row.pop()
                    if len(row) != len(schema):
                        raise ValueError(f"wrong field count for {table}")
                columns = []
                for field, values in zip(schema, zip(*rows, strict=True), strict=True):
                    if case == "vector_search" and pa.types.is_fixed_size_list(field.type):
                        array = pa.array([json.loads(text) for text in values], type=field.type)
                        _validate_vector(array, f"{table}.{field.name}")
                    elif pa.types.is_time(field.type):
                        array = pa.array(
                            [None if v == null else wall_time.fromisoformat(v) for v in values], type=field.type
                        )
                    else:
                        text = pa.array([None if v == null else v for v in values], type=pa.string())
                        array = pc.cast(text, field.type)
                    if array.null_count and not field.nullable:
                        raise ValueError(f"unexpected null in {table}.{field.name}")
                    if pa.types.is_floating(field.type) and pc.any(pc.invert(pc.is_finite(array))).as_py():
                        raise ValueError(f"non-finite value in {table}.{field.name}")
                    columns.append(array)
                yield pa.RecordBatch.from_arrays(columns, schema=schema)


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


def _generated_rows(
    data: Path, manifest: ManifestV2, columns: dict[str, list[str]], parquet_table: str | None
) -> dict[str, int]:
    expected_tables = columns.keys()
    if manifest.tables.keys() != expected_tables:
        raise ValueError(
            f"wrong generated table inventory: missing {sorted(expected_tables - manifest.tables.keys())}, "
            f"extra {sorted(manifest.tables.keys() - expected_tables)}"
        )
    counts = {}
    seen = set()
    extras = manifest.extra_fields
    for table, entries in manifest.tables.items():
        (source_format,) = entries.formats
        files = entries.formats[source_format]
        allowed_formats = {"parquet"} if table == parquet_table else {"csv", "tbl"}
        if source_format not in allowed_formats or not files:
            raise ValueError(f"unexpected generated formats for {table}: {list(entries.formats)}")
        counts[table] = 0
        names = columns[table]
        width = len(names)
        for entry in files:
            path = _source(data, entry.path)
            if path.name.lower().endswith(".parquet") != (source_format == "parquet"):
                raise ValueError(f"unexpected Parquet output: {entry.path}")
            info = path.stat()
            identity = (info.st_dev, info.st_ino)
            if identity in seen or info.st_size != entry.size_bytes:
                raise ValueError(f"duplicate or partial generated file: {entry.path}")
            seen.add(identity)
            metadata = entry.metadata
            has_header = metadata.get("csv_has_header", extras.get("csv_has_header", False))
            if source_format == "parquet":
                rows = pq.read_metadata(path).num_rows
            elif source_format == "csv" or path.suffix == ".csv":
                delimiter = metadata.get("csv_delimiter", extras.get("csv_delimiter", ","))
                quote = metadata.get("csv_quote", extras.get("csv_quote", '"'))
                with path.open(encoding="utf-8", newline="") as file:
                    records = delimited.reader(file, delimiter=delimiter, quotechar=quote, strict=True)
                    if has_header and next(records, None) != names:
                        raise ValueError(f"wrong CSV header for {table}")
                    rows = 0
                    for record in records:
                        if len(record) != width:
                            raise ValueError(f"wrong CSV width for {table}: {len(record)}")
                        rows += 1
            else:
                rows = 0
                with path.open(encoding="utf-8") as stream:
                    if has_header:
                        header = next(stream, "").rstrip("\n").removesuffix("|")
                        if header.split("|") != names:
                            raise ValueError(f"wrong TBL header for {table}")
                    for line in stream:
                        fields = line.rstrip("\n").removesuffix("|").count("|") + 1
                        if fields != width:
                            raise ValueError(f"wrong TBL width for {table}: {fields}")
                        rows += 1
            if rows < 0 or (extras.get("row_counts_source") == "measured" and rows != entry.row_count):
                raise ValueError(f"wrong generated row count for {table}: {rows}, manifest reports {entry.row_count}")
            counts[table] += rows
    return counts


SKEW_LINEITEM_ROWS = {0.01: 60_175, 0.1: 600_572, 1.0: 6_001_215, 10.0: 59_986_052}


def _check_skew_rows(scale: float, counts: dict[str, int]) -> None:
    expected = {
        "nation": 25,
        "region": 5,
        "supplier": int(10_000 * scale),
        "customer": int(150_000 * scale),
        "part": int(200_000 * scale),
        "partsupp": int(800_000 * scale),
        "orders": int(1_500_000 * scale),
        "lineitem": SKEW_LINEITEM_ROWS[scale],
    }
    if counts != expected:
        raise ValueError(f"TPC-H Skew rows differ from the specification: {counts}")


def _match_ssb_domains(generator: Any, scale: float) -> None:
    counts = ssb_specification_row_counts(scale)
    generator._DATE_END = generator._DATE_START + timedelta(days=counts["date"] - 1)
    generator.base_parts = counts["part"] / scale
    if int(generator.base_parts * scale) != counts["part"]:
        raise ValueError(f"cannot match SSB part domain at SF {scale}")


def _generate_seeded_native(case: str, benchmark: Any) -> None:
    if case in {"tpch_skew", "tsbs_devops"}:
        benchmark.generate_data()
        return
    module = importlib.import_module(type(benchmark.data_generator).__module__)
    generate = module.generate_native_benchmark_tables
    module.generate_native_benchmark_tables = partial(generate, seed=SEED)
    try:
        benchmark.generate_data()
    finally:
        module.generate_native_benchmark_tables = generate


def _dbgen_inputs(binary: Path) -> dict[str, str]:
    inputs = {}
    for name, path in (("generator_binary_sha256", binary), ("distributions_sha256", binary.with_name("dists.dss"))):
        with path.open("rb") as file:
            inputs[name] = hashlib.file_digest(file, "sha256").hexdigest()
    return inputs


def _measure(case: str, scale: float, root: Path, backend: str, group_rows: int) -> None:
    import benchbox_datagen

    target, table, sort, _ = CASES[case]
    module, name = target.split(":")
    cls = getattr(importlib.import_module(module), name)
    layout = DataOrganizationConfig(
        table_configs={table: [SortColumn(column, SortOrder(order)) for column, order in sort]},
        compression="none",
        row_group_size=group_rows,
    )
    options: dict[str, Any] = {"data_organization": layout} if backend == "native" else {}
    durability: AbstractContextManager[None] = nullcontext()
    binary = None
    if case == "tpch_skew":
        from benchbox.core.tpch.generator import TPCHDataGenerator, buffered_dbgen_writes
        from benchbox.core.tpch_skew.skew_config import SkewPreset, get_preset_config

        options["skew_config"] = get_preset_config(SkewPreset.MODERATE, seed=SEED)
        if backend == "legacy":
            binary = TPCHDataGenerator(scale_factor=scale, output_dir=root / "base", quiet=True).dbgen_exe
            durability = buffered_dbgen_writes(binary)
    version = benchbox_datagen.__version__ if backend == "native" else None

    def make_benchmark() -> Any:
        benchmark = cls(scale_factor=scale, output_dir=root / "data", seed=SEED, **options)
        bind_datagen_backend(benchmark, backend, version)
        if case == "ssb" and backend == "legacy":
            _match_ssb_domains(benchmark.data_generator, scale)
        return benchmark

    benchmark = None if case == "tsbs_devops" else make_benchmark()
    schemas = None if benchmark is None else get_table_schemas_from_benchmark(benchmark)
    receipt: dict[str, Any] = {"cpu_scope": _cpu_scope(), "pyarrow": pa.__version__}
    if binary is not None:
        receipt.update(_dbgen_inputs(binary))
    manifest = None
    legacy_output = None
    baseline_rss = _worker_peak_rss()
    (root / WORK_START).touch()
    start = mono_time()
    try:
        if benchmark is None:
            benchmark = make_benchmark()
        if schemas is None:
            schemas = get_table_schemas_from_benchmark(benchmark)
        data = Path(benchmark.output_dir).resolve()
        if not data.is_relative_to(root):
            raise ValueError(f"generator output is outside sample directory: {data}")
        if backend == "native":
            receipt["requested_options"] = _requested_options(case, benchmark)
            _generate_seeded_native(case, benchmark)
        else:
            with durability:
                benchmark.generate_data()
            manifest = _manifest(data)
            scratch = root / "conversion"
            scratch.mkdir()
            if case in {"vector_search", "coffeeshop"}:
                expected_schema = _output_schema(case, benchmark, schemas[table])
                ((entry,),) = manifest.tables[table].formats.values()
                source = scratch / f"{table}.parquet"
                convert = _vector_parquet if case == "vector_search" else _coffeeshop_parquet
                convert(_source(data, entry.path), source, expected_schema, group_rows)
            else:
                for files in manifest.tables[table].formats.values():
                    for entry in files:
                        _source(data, entry.path)
                subset = scratch / MANIFEST_FILENAME
                write_manifest(replace(manifest, tables={table: manifest.tables[table]}), subset)
                converted = FormatConversionOrchestrator().convert_benchmark_tables(
                    subset,
                    data,
                    "parquet",
                    schemas,
                    ConversionOptions(
                        compression="none",
                        row_group_size=group_rows,
                        output_dir=scratch,
                        strict_schema=True,
                        validate_row_count=False,
                    ),
                )[table]
                (source,) = converted.output_files
            output = SortedParquetWriter(layout, schema_registry=schemas).write_sorted_from_parquet(
                table, source, root / "organized"
            )
            shutil.rmtree(scratch)
            legacy_output = output
        wall = elapsed_seconds(start)
        worker_peak = _worker_peak_rss()
    finally:
        (root / WORK_END).touch()
    receipt.update(
        wall_s=wall,
        worker_setup_peak_rss_mib=baseline_rss / MIB,
        worker_peak_rss_mib=worker_peak / MIB,
    )
    if binary is not None and not _dbgen_inputs(binary).items() <= receipt.items():
        raise ValueError("legacy dbgen inputs changed during generation")
    _finish_sample(case, scale, root, benchmark, schemas, layout, manifest or _manifest(data), legacy_output, receipt)


def _validate_companion(case: str, table: str, data: Path, manifest: ManifestV2, names: list[str], rows: int) -> None:
    companion = _source(data, table + DELIMITED_EXTENSIONS[case])
    formats = manifest.tables[table]
    (entry,) = formats.formats["parquet"]
    source = replace(
        entry,
        path=companion.relative_to(data).as_posix(),
        size_bytes=companion.stat().st_size,
        row_count=rows,
        metadata={
            "csv_delimiter": "|" if case in {"clickbench", "vector_search"} else ",",
            "csv_has_header": case in {"vector_search", "tsbs_devops"},
        },
    )
    table_files = replace(formats, formats={companion.suffix[1:]: [source]})
    subset = replace(manifest, tables={table: table_files})
    if _generated_rows(data, subset, {table: names}, None)[table] != rows:
        raise ValueError(f"wrong companion row count for {table}")
    digests = {}
    for name, contents in manifest.tables.items():
        if name == table:
            path = companion
        else:
            ((part,),) = contents.formats.values()
            path = _source(data, part.path)
        with path.open("rb") as actual:
            digests[name] = hashlib.file_digest(actual, "sha256").digest()
        path.unlink()
    with tempfile.TemporaryDirectory(dir=data.parent) as directory:
        reference = write_native_tables(
            case,
            manifest.scale_factor,
            Path(directory),
            tables=list(manifest.tables),
            seed=SEED,
            options=manifest.extra_fields.get("native_options"),
        )
        for name, digest in digests.items():
            with reference.files[name].path.open("rb") as expected:
                if digest != hashlib.file_digest(expected, "sha256").digest():
                    raise ValueError(f"wrong native delimited payload for {name}")


def _requested_options(case: str, benchmark: Any) -> dict[str, Any]:
    if case == "tpch_skew":
        return benchmark.skew_config.native_options()
    if case == "tsbs_devops":
        return benchmark.data_generator.native_options
    if case == "vector_search":
        return {"dimensions": benchmark.dimensions}
    return {}


def _finish_sample(
    case: str,
    scale: float,
    root: Path,
    benchmark: Any,
    schemas: dict[str, Any],
    layout: DataOrganizationConfig,
    manifest: ManifestV2,
    legacy_output: Path | None,
    receipt: dict[str, Any],
) -> None:
    import benchbox_datagen

    table = CASES[case][1]
    data = Path(benchmark.output_dir).resolve()
    if not data.is_relative_to(root.resolve()) or data == root.resolve():
        raise ValueError("generated data must be inside the sample scratch directory")
    backend = "legacy" if legacy_output is not None else "native"
    version = benchbox_datagen.__version__ if backend == "native" else None
    manifest_name = "joinorder" if (case, backend) == ("joinorder_synthetic", "legacy") else case
    expected_schema = _output_schema(case, benchmark, schemas[table])
    extras = manifest.extra_fields
    expected_backend = NATIVE_BACKEND_NAME if backend == "native" else "legacy"
    if (
        extras.get("generator_backend", "legacy") != expected_backend
        or (version is not None and extras.get("generator_backend_version") != version)
        or manifest.benchmark != manifest_name
        or manifest.scale_factor != scale
        or (backend == "native" and extras.get("native_seed") != SEED)
    ):
        raise ValueError("generation manifest has the wrong backend, version, benchmark or scale")
    columns = {name: [field["name"] for field in normalize_schema_columns(schema)] for name, schema in schemas.items()}
    counts = _generated_rows(data, manifest, columns, table if backend == "native" else None)
    if case == "ssb" and counts != ssb_specification_row_counts(scale):
        raise ValueError(f"SSB rows differ from the specification: {counts}")
    if case == "tpch_skew":
        _check_skew_rows(scale, counts)
        if backend == "legacy" and receipt["generator_binary_sha256"] != extras["generator_binary_sha256"]:
            raise ValueError("legacy manifest does not identify the selected dbgen")
    secondary_payloads = {
        name: _payload_fingerprint(_legacy_batches(case, name, data, manifest, _output_schema(case, benchmark, schema)))
        for name, schema in schemas.items()
        if name != table
    }
    if legacy_output is not None:
        if extras.get("data_organization"):
            raise ValueError("legacy manifest already contains organized output")
        output = legacy_output
        fingerprint = _payload_fingerprint(_legacy_batches(case, table, data, manifest, expected_schema))
    else:
        physical = extras["data_organization"]
        table_layout = {
            "sort": [col.to_dict() for col in layout.get_sort_columns_for_table(table)],
            "partition": [],
            "cluster": [],
        }
        if (
            physical["tables"] != {table: table_layout}
            or physical["compression"] != "none"
            or physical["row_group_size"] != layout.row_group_size
            or physical["format"] != "parquet"
        ):
            raise ValueError("wrong native organization layout")
        (entry,) = manifest.tables[table].formats["parquet"]
        output = data / entry.path
        _require_single_parquet(root, output)
        _validate_companion(case, table, data, manifest, columns[table], counts[table])
        requested = receipt["requested_options"]
        if extras.get("native_options", {}) != requested:
            raise ValueError("native manifest options differ from the requested workload")
        stream = benchbox_datagen.generate_table(case, table, scale, seed=SEED, options=requested or None)
        with pa.RecordBatchReader.from_stream(stream) as original:
            fingerprint = _payload_fingerprint(original)
    (root / "receipt.json").write_text(
        json.dumps(
            {
                **receipt,
                "expected_payload": fingerprint,
                "secondary_payloads": secondary_payloads,
                "output": str(output.relative_to(root)),
                "expected_rows": counts[table],
                "expected_schema": base64.b64encode(expected_schema.serialize()).decode(),
                "backend_version": extras.get("generator_backend_version"),
                "backend_module": str(Path(benchbox_datagen.__file__).resolve()) if backend == "native" else None,
                "generation_identity": extras.get("data_generation_identity_hash"),
                "layout": extras.get("data_organization"),
                "table_rows": counts,
                "reported_parallel": manifest.parallel,
                "reported_seed": extras.get("native_seed"),
            }
        ),
        encoding="utf-8",
    )


def _output_schema(case: str, benchmark: Any, schema: dict[str, Any]) -> pa.Schema:
    if case == "coffeeshop":
        return pa.schema(
            [
                pa.field(
                    column["name"],
                    pa.time32("ms")
                    if column["type"].upper() == "TIME"
                    else ArrowTypeMapper.map_sql_type_to_arrow(column["type"], strict=True),
                    nullable=column.get("nullable", True),
                )
                for column in normalize_schema_columns(schema)
            ]
        )
    arrow = ArrowTypeMapper.build_arrow_schema(schema, strict=True)
    if case == "vector_search":
        index = arrow.get_field_index("embedding" if "embedding" in arrow.names else "query_vector")
        field = arrow.field(index).with_type(pa.list_(pa.float32(), benchmark.dimensions))
        return arrow.set(index, field)
    return arrow


def _sorted_batches(parquet: pq.ParquetFile, sort: list[tuple[str, str]]) -> Iterator[pa.RecordBatch]:
    columns = [column for column, _ in sort]
    ordering = [(column, {"asc": "ascending", "desc": "descending"}[order]) for column, order in sort]
    previous = None
    for batch in parquet.iter_batches(batch_size=4096):
        keys = batch.select(columns)
        window = pa.Table.from_batches([keys] if previous is None else [previous, keys])
        indices = pc.sort_indices(window, sort_keys=ordering).to_numpy()
        if (indices[1:] < indices[:-1]).any():
            raise ValueError("Parquet is not globally sorted")
        previous = keys.slice(keys.num_rows - 1)
        yield batch


def _parquet_paths(root: Path) -> Iterator[Path]:
    return (path for path in root.rglob("*") if path.name.lower().endswith(".parquet"))


def _require_single_parquet(root: Path, path: Path) -> None:
    if set(_parquet_paths(root)) != {path}:
        raise ValueError("unexpected Parquet output")


def _validate(
    root: Path,
    output: str,
    rows: int,
    schema: pa.Schema,
    sort: list[tuple[str, str]],
    group_rows: int,
    expected_payload: tuple[int, int],
) -> dict[str, Any]:
    path = _source(root, output)
    _require_single_parquet(root, path)
    with pq.ParquetFile(path) as parquet:
        actual = parquet.schema_arrow
        if not actual.equals(schema, check_metadata=False):
            raise ValueError(f"unexpected Parquet schema: {actual}")
        if (actual.metadata or {}).get(PARQUET_WRITER_METADATA_KEY) != ORGANIZED_PARQUET_WRITER.encode():
            raise ValueError("missing organized writer stamp")
        metadata = parquet.metadata
        if rows <= 0 or metadata.num_rows != rows:
            raise ValueError(f"wrong Parquet row count: {metadata.num_rows}, expected {rows}")
        if metadata.num_row_groups != -(-rows // group_rows):
            raise ValueError("unexpected Parquet row-group layout")
        groups = []
        for index in range(metadata.num_row_groups):
            group = metadata.row_group(index)
            groups.append(group.num_rows)
            if group.num_rows != min(group_rows, rows - index * group_rows):
                raise ValueError("unexpected Parquet row-group layout")
            if any(group.column(i).compression != "UNCOMPRESSED" for i in range(group.num_columns)):
                raise ValueError("unexpected Parquet compression")
        if sum(groups) != rows:
            raise ValueError("incomplete Parquet row groups")
        if _payload_fingerprint(_sorted_batches(parquet, sort)) != expected_payload:
            raise ValueError("organized Parquet changed the input payload")
    with path.open("rb") as file:
        digest = hashlib.file_digest(file, "sha256").hexdigest()
    return {
        "parquet_bytes": path.stat().st_size,
        "parquet_sha256": digest,
        "payload": expected_payload,
        "rows": rows,
        "row_groups": groups,
        "schema": str(actual.remove_metadata()),
    }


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


def _observed_bytes(root: Path) -> int:
    total = 0
    for path in _parquet_paths(root):
        try:
            info = path.lstat()
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode):
            total += info.st_size
    return total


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


def _sample(
    case: str,
    scale: float,
    workdir: Path,
    backend: str,
    timeout: float,
    group_rows: int,
    repetition: int,
    wheel_root: Path | None = None,
) -> dict[str, Any]:
    sample = {"backend": backend, "repetition": repetition, "loadavg_start": os.getloadavg()}
    with tempfile.TemporaryDirectory(prefix=f"{backend}-", dir=workdir) as directory:
        root = Path(directory)
        log_path = root / "worker.log"
        start = mono_time()
        reader, writer = socket.socketpair(type=socket.SOCK_DGRAM)
        with (
            reader,
            writer,
            log_path.open("w") as log,
            _managed_worker(
                [
                    sys.executable,
                    *(["-s"] if wheel_root else []),
                    "-m",
                    "_project.scripts.measure_datagen_organized",
                    "_worker",
                    case,
                    str(scale),
                    str(root),
                    backend,
                    str(group_rows),
                    str(writer.fileno()),
                ],
                pass_fds=(writer.fileno(),),
                cwd=REPO,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                env=_worker_env(qualified=wheel_root is not None)
                | {
                    "PYTHONDONTWRITEBYTECODE": "1",
                    **(
                        {
                            "PYTHONNOUSERSITE": "1",
                            "PYTHONSAFEPATH": "1",
                            "PYTHONPATH": os.pathsep.join((str(wheel_root), str(REPO))),
                        }
                        if wheel_root
                        else {}
                    ),
                    "PYTHONPYCACHEPREFIX": str(root / "pycache"),
                    "TMPDIR": directory,
                    "TEMP": directory,
                    "TMP": directory,
                },
            ) as process,
        ):
            peak, failure = _observe(root, timeout, psutil.Process(process.pid), reader, start)
            if failure is None:
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    failure = "worker did not shut down after completion"
        sample["worker_returncode"] = process.returncode
        if failure is None and process.returncode:
            failure = f"exit {process.returncode}"
        sample.update(
            subprocess_wall_s=elapsed_seconds(start),
            sampled_tree_peak_rss_mib=peak / MIB if peak else None,
            loadavg_end=os.getloadavg(),
        )
        if failure:
            with log_path.open("rb") as log:
                log.seek(max(0, log_path.stat().st_size - 2048))
                sample["failed"] = f"{failure}: {log.read().decode(errors='replace').strip()}"
        else:
            try:
                receipt = json.loads((root / "receipt.json").read_text(encoding="utf-8"))
                schema = pa.ipc.read_schema(pa.BufferReader(base64.b64decode(receipt.pop("expected_schema"))))
                expected_payload = tuple(receipt.pop("expected_payload"))
                sample.update(receipt)
                sample.update(
                    _validate(
                        root,
                        receipt["output"],
                        receipt["expected_rows"],
                        schema,
                        CASES[case][2],
                        group_rows,
                        expected_payload,
                    )
                )
            except (OSError, ValueError) as exc:
                sample["failed"] = str(exc)
        sample["observed_parquet_bytes"] = _observed_bytes(root)
    return sample


def _faster_in_both_orders(samples: list[dict[str, Any]]) -> bool:
    for parity in (0, 1):
        times: dict[str, list[float]] = {"native": [], "legacy": []}
        for sample in samples:
            if sample["repetition"] % 2 == parity:
                times[sample["backend"]].append(sample["wall_s"])
        if statistics.median(times["native"]) >= statistics.median(times["legacy"]):
            return False
    return True


def _compare(
    samples: list[dict[str, Any]],
    runs: int,
    budget: tuple[float, int] | None,
    *,
    expected_linux_cpus: int | None = None,
    require_dbgen: bool = False,
) -> dict[str, Any]:
    if (
        runs < 3
        or len(samples) != 2 * runs
        or any("failed" in sample or not sample.get("parquet_bytes") for sample in samples)
    ):
        return {"comparable": False, "reason": "missing or failed samples"}
    keys = {(s["backend"], s["repetition"]) for s in samples}
    if keys != {(backend, i) for backend in ("native", "legacy") for i in range(runs)}:
        return {"comparable": False, "reason": "unpaired samples"}
    if require_dbgen:
        digests = [s.get("generator_binary_sha256") for s in samples if s["backend"] == "legacy"]
        digest = digests[0]
        if (
            not isinstance(digest, str)
            or len(digest) != 64
            or not set(digest) <= set("0123456789abcdef")
            or any(value != digest for value in digests)
        ):
            return {"comparable": False, "reason": "missing or inconsistent legacy dbgen digest"}
        if reason := _generator_binary_staleness({"generator_binary_sha256": digest}, "tpch_skew"):
            return {"comparable": False, "reason": reason}
        inputs = _dbgen_inputs(
            REPO / "benchbox" / "_binaries" / "tpc-h" / f"{sys.platform}-{platform.machine()}" / "dbgen"
        )
        if any(not inputs.items() <= s.items() for s in samples if s["backend"] == "legacy"):
            return {"comparable": False, "reason": "legacy dbgen or dists.dss differs from the packaged pair"}
    if not all(s.get("pyarrow") for s in samples):
        return {"comparable": False, "reason": "missing worker PyArrow version"}
    builds = {(s.get("backend_version"), s.get("backend_module")) for s in samples if s["backend"] == "native"}
    if len(builds) != 1 or not all(builds.copy().pop()):
        return {"comparable": False, "reason": "missing or inconsistent native build identity"}
    for field in ("rows", "schema", "row_groups", "table_rows", "cpu_scope", "pyarrow"):
        if any(s[field] != samples[0][field] for s in samples):
            return {"comparable": False, "reason": f"mismatched {field}"}
    affinity = samples[0]["cpu_scope"]["affinity"]
    capacity = samples[0]["cpu_scope"].get("cpu_capacity")
    if (
        budget is not None
        and expected_linux_cpus is not None
        and (
            affinity is None
            or len(set(affinity)) != expected_linux_cpus
            or not capacity
            or capacity < expected_linux_cpus
        )
    ):
        budget = None
        qualification_reason = f"CPU affinity or quota does not span the standard {expected_linux_cpus} vCPUs"
    else:
        qualification_reason = None
    for backend in ("native", "legacy"):
        if len({s["reported_parallel"] for s in samples if s["backend"] == backend}) != 1:
            return {"comparable": False, "reason": f"{backend} reported inconsistent parallel settings"}
        payloads = {
            json.dumps([s["payload"], s["secondary_payloads"]], sort_keys=True)
            for s in samples
            if s["backend"] == backend
        }
        if len(payloads) != 1:
            return {"comparable": False, "reason": f"{backend} payload changed across repetitions"}
    summaries = {}
    for backend in ("native", "legacy"):
        group = [sample for sample in samples if sample["backend"] == backend]
        tree = [sample["sampled_tree_peak_rss_mib"] for sample in group]
        summaries[backend] = {
            "median_wall_s": statistics.median(s["wall_s"] for s in group),
            "order_balanced_wall_s": statistics.mean(
                statistics.median(s["wall_s"] for s in group if s["repetition"] % 2 == parity) for parity in (0, 1)
            ),
            "max_sampled_tree_rss_mib": max(tree) if all(value is not None for value in tree) else None,
            "max_worker_rss_mib": max(sample["worker_peak_rss_mib"] for sample in group),
        }
    native, legacy = summaries["native"], summaries["legacy"]
    native_tree, legacy_tree = native["max_sampled_tree_rss_mib"], legacy["max_sampled_tree_rss_mib"]
    covered = (
        native_tree is not None
        and legacy_tree is not None
        and all(s["worker_peak_rss_mib"] > s["worker_setup_peak_rss_mib"] for s in samples)
    )
    return {
        "comparable": True,
        "summaries": summaries,
        **({"qualification_reason": qualification_reason, "native_budget": None} if qualification_reason else {}),
        "native_beats_legacy": (
            native["median_wall_s"] < legacy["median_wall_s"]
            and _faster_in_both_orders(samples)
            and max(native_tree, native["max_worker_rss_mib"]) < max(legacy_tree, legacy["max_worker_rss_mib"])
            if covered
            else None
        ),
        "native_meets_budget": (
            native["median_wall_s"] <= budget[0] and max(native_tree, native["max_worker_rss_mib"]) <= budget[1]
            if budget is not None and covered
            else None
        ),
    }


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


def _parse_args() -> tuple[argparse.ArgumentParser, argparse.Namespace, bool]:
    parser = argparse.ArgumentParser(
        description="Collect organized budget candidates at twice the plain Parquet rows in "
        "docs/internal/adr/adr-benchbox-datagen.md (Per-Benchmark Target Budgets)."
    )
    parser.add_argument("--case", action="append", choices=sorted(CASES))
    parser.add_argument("--workdir", required=True, type=Path)
    parser.add_argument("--scales", type=float, nargs="+", default=[1.0])
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--timeout", type=float, default=7200.0)
    parser.add_argument("--legacy-timeout", type=float, help="Override --timeout for each legacy worker, in seconds.")
    parser.add_argument("--row-group-rows", type=int)
    parser.add_argument(
        "--released-wheel",
        type=Path,
        help="Measure SF 1/10 candidates with this pinned wheel. Linux evidence requires the approved workflow artifact.",
    )
    args = parser.parse_args()
    explicit_rows = args.row_group_rows is not None
    if not explicit_rows:
        args.row_group_rows = PARQUET_ROW_GROUP_ROWS
    if args.runs < 3:
        parser.error("at least three paired runs are required")
    if args.legacy_timeout is None:
        args.legacy_timeout = args.timeout
    if not all(
        math.isfinite(n) and n > 0 for n in [args.timeout, args.legacy_timeout, args.row_group_rows, *args.scales]
    ):
        parser.error("scales, timeout and row-group rows must be finite and positive")
    args.case = args.case or sorted(CASES)
    if "tpch_skew" in args.case and not set(args.scales) <= SKEW_LINEITEM_ROWS.keys():
        parser.error("TPC-H Skew requires independent reference counts: use SF 0.01, 0.1, 1 or 10")
    if os.name != "posix":
        parser.error("budget qualification requires quiet macOS arm64 or hosted Linux; diagnostics require POSIX")
    return parser, args, explicit_rows


def main() -> int:
    parser, args, explicit_rows = _parse_args()
    with tempfile.TemporaryDirectory(prefix="organized-wheel-") as wheel_root:
        return _run_measurement(parser, args, explicit_rows, Path(wheel_root))


def _qualification_reason(
    storage: Mapping[str, Any], runner_storage: Mapping[str, Any], host_cpus: int | None
) -> str | None:
    if not _approved_scratch(storage, sys.platform, runner_storage):
        return "workdir is not on the approved local scratch filesystem"
    if sys.platform == "linux" and host_cpus != STANDARD_LINUX_VCPUS:
        return "host CPU count does not match the standard ubuntu-latest runner"
    return None


def _run_measurement(
    parser: argparse.ArgumentParser, args: argparse.Namespace, explicit_rows: bool, wheel_root: Path
) -> int:
    memory_cap_override = os.environ.get(MEMORY_CAP_ENV)
    budgets = {
        (case, scale): _budget(case, scale, args.row_group_rows, memory_cap_override)
        for case in args.case
        for scale in args.scales
    }
    wheel = None
    if args.released_wheel is not None and "ARROW_DEFAULT_MEMORY_POOL" in os.environ:
        parser.error("budget qualification requires the default allocator; unset ARROW_DEFAULT_MEMORY_POOL")
    if args.released_wheel is not None and (explicit_rows or None in budgets.values()):
        parser.error("budget qualification requires SF 1 or 10 and default layout and memory settings")
    initial_load = os.getloadavg()
    head = _checkout_head()
    if args.released_wheel is not None:
        if not _budget_host(sys.platform, platform.machine(), os.environ, initial_load[1], _owns_host_lock()):
            parser.error(
                "budget qualification requires quiet macOS arm64 under make heavy-run or "
                "the GitHub-hosted Ubuntu x86_64 workflow_dispatch runner"
            )
        try:
            _require_qualified_checkout(head)
            wheel = _verified_wheel(args.released_wheel, wheel_root)
        except (BadZipFile, OSError, ValueError, importlib.metadata.PackageNotFoundError) as exc:
            parser.error(str(exc))
    workdir = args.workdir.resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    storage = _storage_provenance(workdir, sys.platform)
    runner_temp = os.environ.get("RUNNER_TEMP")
    runner_storage = (
        _storage_provenance(Path(runner_temp).resolve(), sys.platform)
        if wheel is not None and sys.platform == "linux" and runner_temp
        else {}
    )
    host_cpus = _host_cpu_count()
    qualification_reason = _qualification_reason(storage, runner_storage, host_cpus) if wheel is not None else None
    report: dict[str, Any] = {
        "host": {
            "hostname": platform.node(),
            "platform": platform.platform(),
            "cpu_model": _cpu_model(),
            "loadavg_start": initial_load,
            "cpus": host_cpus,
            "storage": {"workdir": str(workdir), **storage},
            "python": platform.python_version(),
            "parent_pyarrow": pa.__version__,
            "git_head": head,
            "git_dirty": _checkout_dirty(),
            "github": {
                key: os.environ.get(key)
                for key in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_JOB", "RUNNER_NAME", "ImageVersion")
            },
        },
        "settings": {
            "seed": SEED,
            "thread_policy": "Backend defaults with inherited CPU affinity recorded per sample.",
            "durability": "Buffered writes in both arms; neither arm requests host-wide writeback.",
            "wall_statistic": "The absolute limit uses the overall sample median. Relative wins require a lower "
            "overall median and a lower median in each pair order. The equal-weight mean of the two order "
            "medians is diagnostic only.",
            "worker_timeout_s": {"legacy": args.legacy_timeout, "native": args.timeout},
            "qualification_reason": qualification_reason,
            "cleared_thread_env": THREAD_ENV,
            "compression": "none",
            "row_group_rows": args.row_group_rows,
            "explicit_row_group_rows": explicit_rows,
            "organization_memory_cap_override": memory_cap_override,
            "budget_basis": "2 × plain Parquet rows from docs/internal/adr/adr-benchbox-datagen.md",
            "qualification_requested": wheel is not None,
            "evidence_requirement": "Linux results require the original artifact of an approved hosted workflow run.",
            "released_wheel": wheel,
            "payload_accounting": "Typed row count and order-independent sum of SHA-256 row digests "
            "against each backend's own input, checked after measurement.",
            "rss_accounting": "Both comparisons use the larger of the worker OS high-water mark at work completion "
            "and the work-window sampled process-tree peak. No verdict if setup could explain the high-water mark. "
            "Tree samples are taken every 20 ms; shared pages may be counted more than once "
            "and transient child peaks may be missed.",
        },
        "results": [],
    }
    _run_pairs(
        report,
        args,
        dict.fromkeys(budgets) if qualification_reason else budgets,
        wheel,
        expected_linux_cpus=STANDARD_LINUX_VCPUS if sys.platform == "linux" else None,
    )
    qualified_cells = sum(
        result["comparable"] and result.get("native_meets_budget") is not None for result in report["results"]
    )
    report["settings"]["qualification"] = (
        "budget_candidate" if qualified_cells == len(budgets) else "mixed" if qualified_cells else "diagnostic"
    )
    if wheel is not None:
        _require_qualified_checkout(head)
    report["ok"] = (wheel is None or qualified_cells == len(budgets)) and all(
        r["comparable"] and (r["native_budget"] is None or (r["native_beats_legacy"] and r["native_meets_budget"]))
        for r in report["results"]
    )
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


def _run_pairs(
    report: dict[str, Any],
    args: argparse.Namespace,
    budgets: dict[tuple[str, float], tuple[float, int] | None],
    wheel: dict[str, str] | None,
    *,
    expected_linux_cpus: int | None,
) -> None:
    workdir = args.workdir.resolve()
    wheel_root = Path(wheel["module"]).parent.parent if wheel else None
    for (case, scale), budget in budgets.items():
        samples = [
            _sample(
                case,
                scale,
                workdir,
                backend,
                args.legacy_timeout if backend == "legacy" else args.timeout,
                args.row_group_rows,
                repetition,
                wheel_root,
            )
            for repetition in range(args.runs)
            for backend in (("legacy", "native") if repetition % 2 == 0 else ("native", "legacy"))
        ]
        if wheel is not None:
            for sample in samples:
                if sample["backend"] == "native" and (
                    sample.get("backend_version") != wheel["version"] or sample.get("backend_module") != wheel["module"]
                ):
                    sample.setdefault("failed", "worker did not import the verified released wheel")
        budget = budget if wheel is not None else None
        comparison = _compare(
            samples, args.runs, budget, expected_linux_cpus=expected_linux_cpus, require_dbgen=case == "tpch_skew"
        )
        report["results"].append(
            {
                "case": case,
                "scale": scale,
                "sorted_table": CASES[case][1],
                "sort": CASES[case][2],
                "native_budget": budget if comparison.get("native_meets_budget") is not None else None,
                "samples": samples,
                **comparison,
            }
        )


def _terminate(signum: int, frame: Any) -> None:
    raise SystemExit(128 + signum)


if __name__ == "__main__":
    if sys.argv[1:2] == ["_worker"]:
        _, _, case, scale, root, backend, group_rows, fd = sys.argv
        with socket.socket(fileno=int(fd)) as completion:
            _measure(case, float(scale), Path(root), backend, int(group_rows))
            completion.send(str(mono_time()).encode())
    else:
        for name in ("SIGTERM", "SIGHUP"):
            if (sig := getattr(signal, name, None)) is not None and signal.getsignal(sig) != signal.SIG_IGN:
                signal.signal(sig, _terminate)
        sys.exit(main())
