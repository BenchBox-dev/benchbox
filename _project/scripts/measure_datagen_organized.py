from __future__ import annotations

import argparse
import base64
import csv as delimited
import hashlib
import importlib
import json
import math
import os
import platform
import signal
import statistics
import subprocess
import sys
import tempfile
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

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
from benchbox.utils.format_converters import ConversionOptions
from benchbox.utils.format_converters.base import ArrowTypeMapper
from benchbox.utils.native_datagen import (
    DATA_ORGANIZATION_ENV,
    ORGANIZED_PARQUET_WRITER,
    PARQUET_ROW_GROUP_ROWS,
    PARQUET_WRITER_METADATA_KEY,
    bind_datagen_backend,
)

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
WORK_START = "work-start"
WORK_END = "work-end"


def _budget(case: str, scale: float, group_rows: int, memory_cap: str | None) -> tuple[float, int] | None:
    if scale not in DEFAULT_PLAIN_ROWS or group_rows != PARQUET_ROW_GROUP_ROWS or memory_cap is not None:
        return None
    return organized_row(case, scale)


def _worker_env() -> dict[str, str]:
    return {
        **{key: value for key, value in os.environ.items() if key not in THREAD_ENV},
        DATA_ORGANIZATION_ENV: "",
    }


def _manifest(root: Path) -> ManifestV2:
    manifest = load_manifest(root / MANIFEST_FILENAME)
    return manifest if isinstance(manifest, ManifestV2) else upgrade_v1_to_v2(manifest)


def _source(root: Path, name: str) -> Path:
    path = (root / name).resolve()
    if not path.is_relative_to(root) or not path.is_file() or path.stat().st_size == 0:
        raise ValueError(f"missing, empty or out-of-tree output: {name}")
    return path


def _vector_parquet(source: Path, output: Path, schema: pa.Schema, group_rows: int) -> None:
    index = schema.get_field_index("embedding")
    input_schema = schema.set(index, schema.field(index).with_type(pa.string()))
    with (
        csv.open_csv(
            source,
            read_options=csv.ReadOptions(use_threads=False),
            parse_options=csv.ParseOptions(delimiter="|"),
            convert_options=csv.ConvertOptions(column_types=input_schema),
        ) as reader,
        pq.ParquetWriter(output, schema, compression="none") as writer,
    ):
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
            writer.write_batch(pa.RecordBatch.from_arrays(columns, schema=schema), row_group_size=group_rows)


def _cpu_scope() -> dict[str, Any]:
    affinity = psutil.Process().cpu_affinity() if sys.platform == "linux" else None
    return {
        "available_cpus": len(affinity) if affinity is not None else os.cpu_count(),
        "affinity": affinity,
        "arrow_cpu_pool": pa.cpu_count(),
        "arrow_io_pool": pa.io_thread_count(),
    }


def _generated_rows(
    data: Path, manifest: ManifestV2, widths: dict[str, int], parquet_table: str | None
) -> dict[str, int]:
    expected_tables = widths.keys()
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
        for entry in files:
            path = _source(data, entry.path)
            if path in seen or path.stat().st_size != entry.size_bytes:
                raise ValueError(f"duplicate or partial generated file: {entry.path}")
            seen.add(path)
            metadata = entry.metadata
            has_header = metadata.get("csv_has_header", extras.get("csv_has_header", False))
            if source_format == "parquet":
                rows = pq.read_metadata(path).num_rows
            elif source_format == "csv" or path.suffix == ".csv":
                delimiter = metadata.get("csv_delimiter", extras.get("csv_delimiter", ","))
                quote = metadata.get("csv_quote", extras.get("csv_quote", '"'))
                with path.open(encoding="utf-8", newline="") as file:
                    records = delimited.reader(file, delimiter=delimiter, quotechar=quote, strict=True)
                    if has_header:
                        next(records, None)
                    rows = 0
                    for record in records:
                        if len(record) != widths[table]:
                            raise ValueError(f"wrong CSV width for {table}: {len(record)}")
                        rows += 1
            else:
                rows = 0
                with path.open("rb") as stream:
                    if has_header:
                        next(stream, None)
                    for line in stream:
                        fields = line.rstrip(b"\r\n").removesuffix(b"|").count(b"|") + 1
                        if fields != widths[table]:
                            raise ValueError(f"wrong TBL width for {table}: {fields}")
                        rows += 1
            if rows < 0 or (extras.get("row_counts_source") == "measured" and rows != entry.row_count):
                raise ValueError(f"wrong generated row count for {table}: {rows}, manifest reports {entry.row_count}")
            counts[table] += rows
    return counts


def _match_ssb_domains(generator: Any, scale: float) -> None:
    counts = ssb_specification_row_counts(scale)
    generator._DATE_END = generator._DATE_START + timedelta(days=counts["date"] - 1)
    generator.base_parts = counts["part"] / scale
    if int(generator.base_parts * scale) != counts["part"]:
        raise ValueError(f"cannot match SSB part domain at SF {scale}")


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
    if case == "tpch_skew":
        from benchbox.core.tpch_skew.skew_config import SkewPreset, get_preset_config

        options["skew_config"] = get_preset_config(SkewPreset.MODERATE, seed=SEED)
    benchmark = cls(scale_factor=scale, output_dir=root / "data", seed=SEED, **options)

    version = benchbox_datagen.__version__ if backend == "native" else None
    bind_datagen_backend(benchmark, backend, version)
    if case == "ssb" and backend == "legacy":
        _match_ssb_domains(benchmark.data_generator, scale)
    manifest_name = "joinorder" if (case, backend) == ("joinorder_synthetic", "legacy") else case
    cpu_scope = _cpu_scope()
    data = Path(benchmark.output_dir).resolve()
    if not data.is_relative_to(root):
        raise ValueError(f"generator output is outside sample directory: {data}")
    schemas = get_table_schemas_from_benchmark(benchmark)
    expected_schema = ArrowTypeMapper.build_arrow_schema(schemas[table], strict=True)
    if case == "vector_search":
        index = expected_schema.get_field_index("embedding")
        field = expected_schema.field(index).with_type(pa.list_(pa.float32(), benchmark.dimensions))
        expected_schema = expected_schema.set(index, field)
    manifest = None
    legacy_output = None
    (root / WORK_START).touch()
    start = mono_time()
    try:
        benchmark.generate_data()
        if backend == "legacy":
            manifest = _manifest(data)
            scratch = root / "conversion"
            scratch.mkdir()
            if case == "vector_search":
                ((entry,),) = manifest.tables[table].formats.values()
                source = scratch / f"{table}.parquet"
                _vector_parquet(_source(data, entry.path), source, expected_schema, group_rows)
            else:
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
            legacy_output = (source, output)
        wall = elapsed_seconds(start)
    finally:
        (root / WORK_END).touch()
    if manifest is None:
        manifest = _manifest(data)
    extras = manifest.extra_fields
    expected_backend = NATIVE_BACKEND_NAME if backend == "native" else "legacy"
    if (
        extras.get("generator_backend", "legacy") != expected_backend
        or (version is not None and extras.get("generator_backend_version") != version)
        or manifest.benchmark != manifest_name
        or manifest.scale_factor != scale
        or extras.get("native_seed", SEED) != SEED
    ):
        raise ValueError("generation manifest has the wrong backend, version, benchmark or scale")
    widths = {name: len(schema["columns"]) for name, schema in schemas.items()}
    counts = _generated_rows(data, manifest, widths, table if backend == "native" else None)
    if case == "ssb" and counts != ssb_specification_row_counts(scale):
        raise ValueError(f"SSB rows differ from the specification: {counts}")
    if legacy_output is not None:
        if extras.get("data_organization"):
            raise ValueError("legacy manifest already contains organized output")
        intermediate, output = legacy_output
        intermediate.unlink()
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
            or physical["row_group_size"] != group_rows
            or physical["format"] != "parquet"
        ):
            raise ValueError("wrong native organization layout")
        (entry,) = manifest.tables[table].formats["parquet"]
        output = data / entry.path
    (root / "receipt.json").write_text(
        json.dumps(
            {
                "wall_s": wall,
                "output": str(output.relative_to(root)),
                "expected_rows": counts[table],
                "expected_schema": base64.b64encode(expected_schema.serialize()).decode(),
                "backend_version": extras.get("generator_backend_version"),
                "generation_identity": extras.get("data_generation_identity_hash"),
                "layout": extras.get("data_organization"),
                "table_rows": counts,
                "cpu_scope": cpu_scope,
                "reported_parallel": manifest.parallel,
                "reported_seed": extras.get("native_seed"),
            }
        ),
        encoding="utf-8",
    )


def _validate(
    root: Path, output: str, rows: int, schema: pa.Schema, sort: list[tuple[str, str]], group_rows: int
) -> dict[str, Any]:
    path = _source(root, output)
    if set(root.rglob("*.parquet")) != {path}:
        raise ValueError("unexpected Parquet output")
    with pq.ParquetFile(path) as parquet:
        actual = parquet.schema_arrow
        if [(f.name, f.type) for f in actual] != [(f.name, f.type) for f in schema]:
            raise ValueError(f"unexpected Parquet schema: {actual}")
        if (actual.metadata or {}).get(PARQUET_WRITER_METADATA_KEY) != ORGANIZED_PARQUET_WRITER.encode():
            raise ValueError("missing organized writer stamp")
        metadata = parquet.metadata
        if rows <= 0 or metadata.num_rows != rows:
            raise ValueError(f"wrong Parquet row count: {metadata.num_rows}, expected {rows}")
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
        columns = [column for column, _ in sort]
        ordering = [(column, {"asc": "ascending", "desc": "descending"}[order]) for column, order in sort]
        previous = None
        for batch in parquet.iter_batches():
            keys = batch.select(columns)
            window = pa.Table.from_batches([keys] if previous is None else [previous, keys])
            indices = pc.sort_indices(window, sort_keys=ordering).to_numpy()
            if (indices[1:] < indices[:-1]).any():
                raise ValueError("Parquet is not globally sorted")
            previous = keys.slice(keys.num_rows - 1)
    with path.open("rb") as file:
        digest = hashlib.file_digest(file, "sha256").hexdigest()
    return {
        "parquet_bytes": path.stat().st_size,
        "parquet_sha256": digest,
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


def _observe(process: subprocess.Popen, workdir: Path, timeout: float, root: psutil.Process) -> tuple[int, str | None]:
    start = mono_time()
    started, ended = workdir / WORK_START, workdir / WORK_END
    peak = 0
    while True:
        if started.exists() and not ended.exists():
            rss = _tree_rss(root)
            if not ended.exists():
                peak = max(peak, rss)
        remaining = timeout - elapsed_seconds(start)
        if remaining <= 0:
            if hasattr(signal, "SIGKILL"):
                os.killpg(process.pid, signal.SIGKILL)
            else:
                process.kill()
            process.wait()
            return peak, f"timed out after {timeout:g} s"
        try:
            status = process.wait(timeout=min(RSS_INTERVAL_S, remaining))
        except subprocess.TimeoutExpired:
            continue
        if status:
            return peak, f"exit {status}"
        return peak, None if peak else "no process-tree RSS samples during measured work"


def _sample(
    case: str, scale: float, workdir: Path, backend: str, timeout: float, group_rows: int, repetition: int
) -> dict[str, Any]:
    sample = {"backend": backend, "repetition": repetition, "loadavg_start": os.getloadavg()}
    with tempfile.TemporaryDirectory(prefix=f"{backend}-", dir=workdir) as directory:
        root = Path(directory)
        log_path = root / "worker.log"
        start = mono_time()
        with (
            log_path.open("w") as log,
            subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "_project.scripts.measure_datagen_organized",
                    "_worker",
                    case,
                    str(scale),
                    str(root),
                    backend,
                    str(group_rows),
                ],
                cwd=Path(__file__).resolve().parents[2],
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                env=_worker_env(),
            ) as process,
        ):
            peak, failure = _observe(process, root, timeout, psutil.Process(process.pid))
        sample.update(
            subprocess_wall_s=elapsed_seconds(start), peak_rss_mib=peak / (1 << 20), loadavg_end=os.getloadavg()
        )
        if failure:
            with log_path.open("rb") as log:
                log.seek(max(0, log_path.stat().st_size - 2048))
                sample["failed"] = f"{failure}: {log.read().decode(errors='replace').strip()}"
        else:
            try:
                receipt = json.loads((root / "receipt.json").read_text(encoding="utf-8"))
                schema = pa.ipc.read_schema(pa.BufferReader(base64.b64decode(receipt.pop("expected_schema"))))
                sample.update(receipt)
                sample.update(
                    _validate(root, receipt["output"], receipt["expected_rows"], schema, CASES[case][2], group_rows)
                )
            except (OSError, ValueError) as exc:
                sample["failed"] = str(exc)
        sample["observed_parquet_bytes"] = sum(path.stat().st_size for path in root.rglob("*.parquet"))
    return sample


def _compare(samples: list[dict[str, Any]], runs: int, budget: tuple[float, int] | None) -> dict[str, Any]:
    if (
        runs < 3
        or len(samples) != 2 * runs
        or any("failed" in sample or not sample.get("parquet_bytes") for sample in samples)
    ):
        return {"comparable": False, "reason": "missing or failed samples"}
    keys = {(s["backend"], s["repetition"]) for s in samples}
    if keys != {(backend, i) for backend in ("native", "legacy") for i in range(runs)}:
        return {"comparable": False, "reason": "unpaired samples"}
    for field in ("rows", "schema", "row_groups", "table_rows", "cpu_scope"):
        if any(s[field] != samples[0][field] for s in samples):
            return {"comparable": False, "reason": f"mismatched {field}"}
    for backend in ("native", "legacy"):
        if len({s["reported_parallel"] for s in samples if s["backend"] == backend}) != 1:
            return {"comparable": False, "reason": f"{backend} reported inconsistent parallel settings"}
    summaries = {
        backend: {
            "median_wall_s": statistics.median(s["wall_s"] for s in samples if s["backend"] == backend),
            "max_peak_rss_mib": max(s["peak_rss_mib"] for s in samples if s["backend"] == backend),
        }
        for backend in ("native", "legacy")
    }
    native, legacy = summaries["native"], summaries["legacy"]
    return {
        "comparable": True,
        "summaries": summaries,
        "native_beats_legacy": all(native[key] < legacy[key] for key in native),
        "native_meets_budget": (
            native["median_wall_s"] <= budget[0] and native["max_peak_rss_mib"] <= budget[1]
            if budget is not None
            else None
        ),
    }


def _cpu_model() -> str:
    if sys.platform == "linux":
        for line in Path("/proc/cpuinfo").read_text(encoding="utf-8").splitlines():
            key, _, value = line.partition(":")
            if key.strip() == "model name":
                return value.strip()
    if sys.platform == "darwin":
        return subprocess.check_output(["sysctl", "-n", "machdep.cpu.brand_string"], text=True).strip()
    return platform.processor()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Compare organized generation with an absolute gate at twice the plain Parquet rows in "
        "docs/internal/adr/adr-benchbox-datagen.md (Per-Benchmark Target Budgets)."
    )
    parser.add_argument("--case", action="append", choices=sorted(CASES))
    parser.add_argument("--workdir", required=True, type=Path)
    parser.add_argument("--scales", type=float, nargs="+", default=[1.0])
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--timeout", type=float, default=7200.0)
    parser.add_argument("--row-group-rows", type=int, default=PARQUET_ROW_GROUP_ROWS)
    args = parser.parse_args()
    if args.runs < 3:
        parser.error("at least three paired runs are required")
    if not all(math.isfinite(n) and n > 0 for n in [args.timeout, args.row_group_rows, *args.scales]):
        parser.error("scales, timeout and row-group rows must be finite and positive")
    initial_load = os.getloadavg()
    memory_cap_override = os.environ.get(MEMORY_CAP_ENV)
    cases = args.case or sorted(CASES)
    budgets = {
        (case, scale): _budget(case, scale, args.row_group_rows, memory_cap_override)
        for case in cases
        for scale in args.scales
    }
    if sys.platform == "darwin" and any(budget is not None for budget in budgets.values()):
        if not os.environ.get("BENCHBOX_TEST_SESSION_OWNER") or initial_load[1] >= 3:
            parser.error("maintainer budget runs require make heavy-run and a starting 5-minute load below 3")
    workdir = args.workdir.resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    report: dict[str, Any] = {
        "host": {
            "hostname": platform.node(),
            "platform": platform.platform(),
            "cpu_model": _cpu_model(),
            "loadavg_start": initial_load,
            "cpus": os.cpu_count(),
            "python": platform.python_version(),
            "git_head": subprocess.check_output(
                ["git", "rev-parse", "HEAD"],
                cwd=Path(__file__).resolve().parents[2],
                encoding="utf-8",
            ).strip(),
            "github": {
                key: os.environ.get(key)
                for key in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_JOB", "RUNNER_NAME", "ImageVersion")
            },
        },
        "settings": {
            "seed": SEED,
            "thread_policy": "Unmodified backend defaults on the same runner; no affinity or thread-count override.",
            "cleared_thread_env": THREAD_ENV,
            "compression": "none",
            "row_group_rows": args.row_group_rows,
            "organization_memory_cap_override": memory_cap_override,
            "budget_basis": "2 × plain Parquet rows from docs/internal/adr/adr-benchbox-datagen.md",
            "rss_accounting": "Peak sampled summed process-tree RSS during measured work (20 ms); "
            "shared pages may be counted more than once and transient peaks may be missed.",
        },
        "results": [],
    }
    for (case, scale), budget in budgets.items():
        samples = [
            _sample(case, scale, workdir, backend, args.timeout, args.row_group_rows, repetition)
            for repetition in range(args.runs)
            for backend in (("legacy", "native") if repetition % 2 == 0 else ("native", "legacy"))
        ]
        comparison = _compare(samples, args.runs, budget)
        report["results"].append(
            {
                "case": case,
                "scale": scale,
                "sorted_table": CASES[case][1],
                "sort": CASES[case][2],
                "native_budget": budget,
                "samples": samples,
                **comparison,
            }
        )
    report["ok"] = all(
        r["comparable"] and (r["native_budget"] is None or (r["native_beats_legacy"] and r["native_meets_budget"]))
        for r in report["results"]
    )
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    if sys.argv[1:2] == ["_worker"]:
        _, _, case, scale, root, backend, group_rows = sys.argv
        _measure(case, float(scale), Path(root), backend, int(group_rows))
    else:
        sys.exit(main())
