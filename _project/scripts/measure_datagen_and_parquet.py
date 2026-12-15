from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import platform
import re
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, time
from itertools import islice, zip_longest
from pathlib import Path
from typing import Any

from benchbox.utils.clock import elapsed_seconds, mono_time
from benchbox.utils.datagen_backend import (
    NATIVE_BACKEND_NAME,
    backend_omits_dbgen_version,
    manifest_backend_name,
    resolve_bound_backend,
)
from benchbox.utils.datagen_manifest import get_table_files
from benchbox.utils.native_datagen import bind_datagen_backend
from benchbox.utils.process_group import kill_process_group

BENCHMARKS = [
    "tpch",
    "tpcds",
    "ssb",
    "h2odb",
    "tsbs_devops",
    "vector_search",
    "coffeeshop",
    "amplab",
    "clickbench",
    "joinorder_synthetic",
    "tpch_skew",
]


def _make_benchmark(name: str, scale: float, out: Path) -> Any:
    if name == "tpch":
        from benchbox.core.tpch.benchmark import TPCHBenchmark

        return TPCHBenchmark(
            scale_factor=scale, output_dir=out, force_regenerate=True, enable_compression=False, quiet=True
        )
    if name == "tpcds":
        from benchbox.core.tpcds.benchmark import TPCDSBenchmark

        return TPCDSBenchmark(
            scale_factor=scale, output_dir=out, force_regenerate=True, enable_compression=False, quiet=True
        )
    if name == "ssb":
        from benchbox.core.ssb.benchmark import SSBBenchmark

        return SSBBenchmark(scale_factor=scale, output_dir=out, enable_compression=False, quiet=True)
    if name == "h2odb":
        from benchbox.core.h2odb.benchmark import H2OBenchmark

        return H2OBenchmark(scale_factor=scale, output_dir=out, enable_compression=False, quiet=True)
    if name == "tsbs_devops":
        from benchbox.core.tsbs_devops.benchmark import TSBSDevOpsBenchmark

        return TSBSDevOpsBenchmark(
            scale_factor=scale, output_dir=out, force_regenerate=True, enable_compression=False, quiet=True
        )
    if name == "vector_search":
        from benchbox.core.vector_search.benchmark import VectorSearchBenchmark

        return VectorSearchBenchmark(scale_factor=scale, output_dir=out, enable_compression=False, quiet=True)
    if name == "coffeeshop":
        from benchbox.core.coffeeshop.benchmark import CoffeeShopBenchmark

        return CoffeeShopBenchmark(scale_factor=scale, output_dir=out, enable_compression=False, quiet=True)
    if name == "amplab":
        from benchbox.core.amplab.benchmark import AMPLabBenchmark

        return AMPLabBenchmark(scale_factor=scale, output_dir=out, enable_compression=False, quiet=True)
    if name == "clickbench":
        from benchbox.core.clickbench.benchmark import ClickBenchBenchmark
        from benchbox.core.clickbench.generator import ClickBenchDataGenerator

        bench = ClickBenchBenchmark(scale_factor=scale, output_dir=out, enable_compression=False, quiet=True)
        bench._synthetic_gen = ClickBenchDataGenerator(scale_factor=scale, output_dir=out, enable_compression=False)
        return bench
    if name == "joinorder_synthetic":
        from benchbox.core.joinorder_synthetic.benchmark import JoinOrderSyntheticBenchmark

        return JoinOrderSyntheticBenchmark(
            scale_factor=scale, output_dir=out, force_regenerate=True, enable_compression=False, quiet=True
        )
    if name == "tpch_skew":
        from benchbox.core.tpch_skew.benchmark import TPCHSkewBenchmark

        return TPCHSkewBenchmark(
            scale_factor=scale, output_dir=out, force_regenerate=True, enable_compression=False, quiet=True
        )
    raise ValueError(f"Unknown benchmark: {name}")


_LEGACY_FIXED_DIALECTS: dict[str, tuple[str, bool]] = {
    "tsbs_devops": (",", True),
    "vector_search": ("|", True),
    "coffeeshop": (",", False),
    "joinorder_synthetic": (",", False),
}


def _legacy_map_sql_type(sql_type: str) -> Any:
    import pyarrow as pa

    sql_upper = sql_type.upper().strip()
    if sql_upper in ("INTEGER", "INT", "BIGINT", "SMALLINT", "TINYINT", "HUGEINT"):
        return pa.int64()
    if sql_upper.startswith("DECIMAL"):
        if "(" in sql_upper and ")" in sql_upper:
            parts = sql_upper[sql_upper.index("(") + 1 : sql_upper.index(")")].split(",")
            return pa.decimal128(int(parts[0].strip()), int(parts[1].strip()) if len(parts) > 1 else 0)
        return pa.decimal128(15, 2)
    if sql_upper == "DATE":
        return pa.date32()
    if sql_upper == "TIMESTAMP":
        return pa.timestamp("us")
    if sql_upper.startswith(("VARCHAR", "CHAR")):
        return pa.string()
    if sql_upper in ("FLOAT", "REAL"):
        return pa.float32()
    if sql_upper == "DOUBLE":
        return pa.float64()
    if sql_upper in ("BOOLEAN", "BOOL"):
        return pa.bool_()
    return pa.string()


def _legacy_schema_fields(raw_schema: dict[str, Any]) -> Any:
    import pyarrow as pa

    cols = raw_schema["columns"]
    fields = []
    if isinstance(cols, dict):
        for col_name, spec in cols.items():
            sql_type = spec.get("type", "VARCHAR") if isinstance(spec, dict) else str(spec)
            nullable = spec.get("nullable", True) if isinstance(spec, dict) else True
            fields.append(pa.field(col_name, _legacy_map_sql_type(sql_type), nullable=nullable))
        return pa.schema(fields)
    for col in cols:
        if isinstance(col, str):
            tokens = col.strip().split()
            col_name = tokens[0].strip('"`[]')
            sql_type = tokens[1] if len(tokens) > 1 else "VARCHAR"
            nullable = "NOT NULL" not in col.upper()
        else:
            col_name = col["name"]
            sql_type = col["type"]
            nullable = col.get("nullable", True)
        fields.append(pa.field(col_name, _legacy_map_sql_type(sql_type), nullable=nullable))
    return pa.schema(fields)


def _source_quote(path: Path, metadata: dict[str, Any]) -> str | None:
    return metadata.get("csv_quote", '"' if path.suffix == ".csv" else None) or None


def _legacy_convert_table(
    entries: list[dict[str, Any]],
    data_dir: Path,
    arrow_schema: Any,
    dialect: tuple[str, bool],
    manifest: dict[str, Any],
    output_path: Path,
) -> None:
    import pyarrow.csv as pacsv
    import pyarrow.parquet as pq

    names = arrow_schema.names
    with pq.ParquetWriter(output_path, arrow_schema, compression="SNAPPY") as writer:
        for entry in entries:
            src = data_dir / entry["path"]
            metadata = manifest | (entry.get("metadata") or {})
            delimiter = metadata.get("csv_delimiter", dialect[0])
            header = metadata.get("csv_has_header", dialect[1])
            null = metadata.get("csv_null_marker", "")
            with src.open(encoding="utf-8") as stream:
                if header:
                    stream.readline()
                sample = stream.readline().rstrip("\r\n")
            trailing = (
                src.suffix in {".tbl", ".dat"} and sample.endswith(delimiter) and sample.count(delimiter) == len(names)
            )
            with pacsv.open_csv(
                src,
                read_options=pacsv.ReadOptions(
                    column_names=[*names, "_trailing_empty"] if trailing else names,
                    skip_rows=int(header),
                ),
                parse_options=pacsv.ParseOptions(delimiter=delimiter, quote_char=_source_quote(src, metadata) or False),
                convert_options=pacsv.ConvertOptions(
                    column_types=arrow_schema,
                    null_values=[] if null is None else [null],
                    strings_can_be_null=True,
                    include_columns=names,
                ),
            ) as reader:
                for batch in reader:
                    writer.write_batch(batch.cast(arrow_schema))


def _run_legacy_reference_worker(bench: str, sf: float, data_dir: Path, pq_dir: Path) -> None:
    from benchbox.core.runner.runner import get_table_schemas_from_benchmark

    instance = _make_benchmark(bench, sf, data_dir)
    manifest = json.loads((data_dir / "_datagen_manifest.json").read_text(encoding="utf-8"))
    schemas = get_table_schemas_from_benchmark(instance)
    pq_dir.mkdir(parents=True, exist_ok=True)
    dialect = _LEGACY_FIXED_DIALECTS.get(bench, ("|", False))
    t0 = mono_time()
    converted: list[str] = []
    errors: list[str] = []
    for table_name in manifest["tables"]:
        try:
            entries = _generation_inputs(manifest, table_name)
            if not entries:
                raise ValueError("missing reference inputs")
            _legacy_convert_table(
                entries,
                data_dir,
                _legacy_schema_fields(schemas[table_name]),
                dialect,
                manifest,
                pq_dir / f"{table_name}.parquet",
            )
            converted.append(table_name)
        except Exception as exc:
            errors.append(f"{table_name}: {exc}")
    dt = elapsed_seconds(t0)
    print(
        "RESULT:"
        + json.dumps(
            {
                "wall_s": round(dt, 4),
                "converted_tables": sorted(converted),
                "errors": errors,
            }
        )
    )


def _synthetic_counts(bench: str, sf: float, root: Path, backend: str | None) -> dict[str, int]:
    if bench == "ssb":
        from benchbox.core.ssb.row_counts import ssb_specification_row_counts

        counts = ssb_specification_row_counts(sf)
        if backend != "benchbox-datagen":
            counts.update(date=2557, part=int(200_000 * sf))
        return counts
    if bench == "vector_search":
        from benchbox.core.vector_search.generator import BASE_VECTORS, NUM_QUERY_VECTORS

        return {"vectors": max(1, int(BASE_VECTORS * sf)), "vector_queries": NUM_QUERY_VECTORS}

    instance = _make_benchmark(bench, sf, root)
    if bench == "clickbench":
        return {"hits": instance._synthetic_gen.base_records}
    generator = instance.data_generator
    if bench in {"coffeeshop", "joinorder_synthetic"}:
        return generator._expected_native_rows()
    if bench == "h2odb":
        return {"trips": int(generator.base_trips * sf)}
    if bench == "amplab":
        return {
            "rankings": int(generator.base_rankings * sf),
            "documents": int(generator.base_documents * sf),
            "uservisits": int(generator.base_uservisits * sf),
        }
    if bench == "tsbs_devops":
        hosts = generator.num_hosts
        rows = hosts * (generator.duration_days * 86400 // generator.interval_seconds)
        return {"tags": hosts, "cpu": rows, "mem": rows, "disk": 2 * rows, "net": 2 * rows}
    raise ValueError(f"No independent row counts for {bench}")


_TPCH_LINEITEM_ROWS = {0.01: 60_175, 0.1: 600_572, 1.0: 6_001_215, 10.0: 59_986_052}
_DSDGEN_SF001_FACT_ROWS = {
    "catalog_returns": 1_377,
    "catalog_sales": 14_313,
    "store_returns": 2_829,
    "store_sales": 28_810,
    "web_returns": 685,
    "web_sales": 7_212,
}


@contextmanager
def _primary_key_writer(root: Path, table: str, fields: list[Any]) -> Iterator[Any]:
    if not fields:
        yield None
        return

    import duckdb
    import pyarrow as pa
    import pyarrow.parquet as pq

    with tempfile.TemporaryDirectory(dir=root) as scratch:
        path = Path(scratch) / "keys.parquet"
        with pq.ParquetWriter(path, pa.schema(fields), compression="none", use_dictionary=False) as writer:
            yield writer
        with duckdb.connect(config={"memory_limit": "1GB", "threads": 2, "temp_directory": scratch}) as conn:
            duplicate = conn.execute(
                "SELECT * FROM read_parquet(?) GROUP BY ALL HAVING count(*) > 1 LIMIT 1", [str(path)]
            ).fetchone()
            if duplicate is not None:
                raise ValueError(f"{table}: duplicate primary key {duplicate}")


def _record_counts(bench: str, sf: float, root: Path, manifest: dict[str, Any]) -> dict[str, int]:
    import pyarrow as pa

    from benchbox.core.runner.runner import get_table_schemas_from_benchmark
    from benchbox.utils.format_converters.base import ArrowTypeMapper, normalize_schema_columns

    instance = _make_benchmark(bench, sf, root)
    schemas = get_table_schemas_from_benchmark(instance)
    declared_types = {
        "TIME": pa.time32("s"),
        "TINYINT": pa.int8(),
        "SMALLINT": pa.int16(),
        "INT": pa.int32(),
        "INTEGER": pa.int32(),
    }
    counts = {}
    for table in manifest["tables"]:
        fields = []
        keys = []
        for column in normalize_schema_columns(schemas[table]):
            sql_type = column["type"].strip().upper()
            kind = declared_types.get(sql_type) or ArrowTypeMapper.map_sql_type_to_arrow(sql_type, strict=True)
            width = re.fullmatch(r"(?:VAR)?CHAR\((\d+)\)", sql_type)
            metadata = {"max_chars": width[1]} if width else None
            fields.append(pa.field(column["name"], kind, nullable=column.get("nullable", True), metadata=metadata))
            if bench in {"tpch", "tpcds"} and column.get("primary_key"):
                keys.append(fields[-1])
        schema = pa.schema(fields)
        with _primary_key_writer(root, table, keys) as writer:
            counts[table] = sum(
                _count_records(
                    root / entry["path"],
                    bench,
                    table,
                    schema,
                    manifest | (entry.get("metadata") or {}),
                    instance,
                    writer,
                )
                for entry in _generation_inputs(manifest, table)
            )
    return counts


_FLOAT32_MAX = float.fromhex("0x1.fffffep+127")


def _verify_vector(text: str, dimensions: int) -> None:
    vector = json.loads(text)
    if not isinstance(vector, list) or len(vector) != dimensions:
        raise ValueError("incomplete vector")
    if not all(type(value) in (int, float) and abs(value) <= _FLOAT32_MAX for value in vector):
        raise ValueError("vector must contain only finite numbers")


def _verify_dsdgen_arguments(arguments: str, scale: float) -> None:
    values = iter(arguments.lower().split())
    options: dict[str, str] = {}
    for token in values:
        name = token[1:]
        if token[0] not in "-/" or name in options:
            raise ValueError("invalid dbgen_version arguments")
        if name in {"verbose", "quiet", "force"}:
            options[name] = "y"
            continue
        value = next(values, "")
        if name == "scale":
            valid = re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value) and float(value) == scale
        elif name in {"parallel", "child"}:
            valid = value.isascii() and value.isdecimal() and 1 <= int(value) <= 64
        else:
            valid = value == {"terminate": "n", "filter": "y", "table": "dbgen_version"}.get(name)
        if not valid:
            raise ValueError("invalid dbgen_version arguments")
        options[name] = value
    if "scale" not in options or ("parallel" in options) != ("child" in options):
        raise ValueError("incomplete dbgen_version arguments")
    if "child" in options and int(options["child"]) > int(options["parallel"]):
        raise ValueError("dbgen_version child exceeds parallel worker count")


def _is_local_time(value: str) -> bool:
    return len(value) == 8 and time.fromisoformat(value).isoformat() == value


def _verify_dbgen_version(record: list[str], scale: float) -> None:
    version, day, clock, arguments = record
    if not all(field.strip() for field in record):
        raise ValueError("tpcds.dbgen_version: incomplete record")
    if (
        not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version)
        or len(version) > 16
        or date.fromisoformat(day).isoformat() != day
        or not _is_local_time(clock)
        or len(arguments) > 200
    ):
        raise ValueError("invalid dbgen_version record")
    _verify_dsdgen_arguments(arguments, scale)


def _verify_columns(table: str, schema: Any, records: list[list[str]], null: str | None, writer: Any = None) -> None:
    import pyarrow as pa
    import pyarrow.compute as pc

    keys = []
    for field, values in zip(schema, zip(*records, strict=True), strict=True):
        column = pa.array([None if v == null else v for v in values], type=pa.string())
        if column.null_count and not field.nullable:
            raise ValueError(f"missing required value in {table}.{field.name}")
        typed = column
        if pa.types.is_time(field.type):
            for value in values:
                if value != null and not _is_local_time(value):
                    raise ValueError(f"invalid time in {table}.{field.name}")
        elif pa.types.is_string(field.type):
            width = (field.metadata or {}).get(b"max_chars")
            if width and (pc.max(pc.utf8_length(column)).as_py() or 0) > int(width):
                raise ValueError(f"value exceeds declared width in {table}.{field.name}")
        else:
            try:
                typed = pc.cast(column, field.type)
            except pa.ArrowInvalid as exc:
                raise ValueError(f"invalid value in {table}.{field.name}: {exc}") from exc
            if pa.types.is_floating(field.type) and pc.any(pc.invert(pc.is_finite(typed))).as_py():
                raise ValueError(f"non-finite value in {table}.{field.name}")
        if writer is not None and field.name in writer.schema.names:
            if column.null_count:
                raise ValueError(f"null primary key in {table}.{field.name}")
            keys.append(typed)
    if writer is not None:
        writer.write_batch(pa.RecordBatch.from_arrays(keys, schema=writer.schema))


def _count_records(path: Path, bench: str, table: str, schema: Any, metadata: dict, instance: Any, writer: Any) -> int:
    names = schema.names
    delimiter, header = _LEGACY_FIXED_DIALECTS.get(bench, ("|", False))
    delimiter = metadata.get("csv_delimiter", delimiter)
    quote = _source_quote(path, metadata)
    rows = 0
    with path.open(encoding="utf-8", newline="") as file:
        if file.buffer.seek(0, os.SEEK_END):
            file.buffer.seek(-1, os.SEEK_END)
            if file.buffer.read(1) != b"\n":
                raise ValueError(f"{bench}.{table}: incomplete record at end of file")
            file.seek(0)
        records = csv.reader(file, delimiter=delimiter, quotechar=quote, strict=True)
        if metadata.get("csv_has_header", header) and next(records, None) != names:
            raise ValueError(f"{bench}.{table}: invalid header")
        while batch := list(islice(records, 1024)):
            for index, record in enumerate(batch, rows + 1):
                if len(record) == len(names) + 1 and not record[-1] and path.suffix in {".dat", ".tbl"}:
                    record.pop()
                if len(record) != len(names):
                    raise ValueError(f"{bench}.{table}: incomplete record {index}")
                if bench == "vector_search":
                    _verify_vector(record[1], instance.dimensions)
                if table == "dbgen_version":
                    _verify_dbgen_version(record, instance.scale_factor)
            _verify_columns(table, schema, batch, metadata.get("csv_null_marker", ""), writer)
            rows += len(batch)
    return rows


def _check_generated_rows(bench: str, sf: float, root: Path, manifest: dict[str, Any]) -> None:
    if bench in {"tpch", "tpch_skew", "tpcds"}:
        _check_tpc_rows("tpch" if bench == "tpch_skew" else bench, sf, root, manifest)
        return

    reference = _synthetic_counts(bench, sf, root, manifest_backend_name(manifest.get("generator_backend")))
    for name, rows in _record_counts(bench, sf, root, manifest).items():
        expected = reference[name]
        if rows != expected or not rows:
            raise ValueError(f"{bench}.{name} SF {sf}: expected {expected} rows, found {rows}")
    if reference.keys() != manifest["tables"].keys():
        raise ValueError(f"{bench} SF {sf}: incomplete synthetic workload")


def _check_tpc_rows(bench: str, sf: float, root: Path, manifest: dict[str, Any]) -> None:
    from benchbox.utils.data_validation import BenchmarkDataValidator
    from benchbox.utils.tpcds_row_counts import tpcds_spec_row_count, tpcds_subscale_row_count

    counts = _record_counts(bench, sf, root, manifest)
    if bench == "tpcds" and "dbgen_version" in counts and counts["dbgen_version"] != 1:
        raise ValueError(f"tpcds.dbgen_version SF {sf}: expected 1 row, found {counts['dbgen_version']}")

    validator = BenchmarkDataValidator(bench, sf)
    for name, expectation in validator.table_expectations.items():
        if bench == "tpcds":
            expected = tpcds_spec_row_count(name, sf)
            if sf == 0.01:
                expected = _DSDGEN_SF001_FACT_ROWS.get(name, tpcds_subscale_row_count(name, sf))
        elif name == "lineitem":
            expected = _TPCH_LINEITEM_ROWS.get(sf)
        elif sf < 1 and name not in {"region", "nation"} and sf == round(sf, 3):
            expected = validator.TPCH_TABLE_EXPECTATIONS[name].expected_rows * round(sf * 1000) // 1000
        else:
            expected = expectation.expected_rows
        rows = counts.get(name, 0)
        if expected is None:
            raise ValueError(f"{bench}.{name} SF {sf}: no independent row-count reference")
        if rows != expected:
            raise ValueError(f"{bench}.{name} SF {sf}: expected {expected} rows, found {rows}")


def _generation_inputs(manifest: dict[str, Any], table: str) -> list[dict[str, Any]]:
    source = manifest["tables"][table]
    if isinstance(source, dict):
        formats = source.get("formats", {})
        if len(formats) != 1 or next(iter(formats)).lower() not in {"tbl", "dat", "csv"}:
            raise ValueError(f"Expected a single delimited source format for {table}")
    return get_table_files(manifest, table)


def _table_sizes(data_dir: Path, manifest: dict[str, Any], expected: set[str]) -> dict[Path, int]:
    if not expected or set(manifest["tables"]) != expected:
        raise ValueError("Generated tables differ from the requested benchmark")
    files: dict[Path, int] = {}
    root = data_dir.resolve()
    for table in sorted(expected):
        entries = _generation_inputs(manifest, table)
        if not entries:
            raise ValueError(f"Missing files for {table}")
        for entry in entries:
            source = root / entry["path"]
            path = source.resolve(strict=True)
            if source != path or not path.is_relative_to(root) or path in files or not path.is_file():
                raise ValueError(f"Invalid table file for {table}: {path}")
            size = path.stat().st_size
            if not size or size != entry["size_bytes"]:
                raise ValueError(f"Empty or incomplete table file for {table}: {path}")
            files[path] = size
    return files


def _generation_result(instance: Any, bench: str, data_dir: Path, backend: str | None) -> dict[str, Any]:
    from benchbox.core.runner.runner import get_table_schemas_from_benchmark

    manifest = json.loads((data_dir / "_datagen_manifest.json").read_text(encoding="utf-8"))
    actual = manifest_backend_name(manifest.get("generator_backend")) or backend
    if not actual:
        raise RuntimeError(f"Missing measured backend for {bench}")
    if backend is not None and actual != backend:
        raise RuntimeError(f"Expected {backend} generation for {bench}, got {actual}")
    expected = set(get_table_schemas_from_benchmark(instance))
    if bench == "tpcds" and backend_omits_dbgen_version(actual):
        expected.discard("dbgen_version")
    files = _table_sizes(data_dir, manifest, expected)
    root = data_dir.resolve()
    return {
        "output_bytes": sum(files.values()),
        "source_sha256": {str(path.relative_to(root)): _sha256(path) for path in files},
        "file_count": len(files),
        "tables": sorted(expected),
        "generator_backend": actual,
    }


def _conversion_inputs(manifest_path: Path) -> list[str]:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest_backend_name(manifest.get("generator_backend")) == NATIVE_BACKEND_NAME:
        raise ValueError(
            "Native Parquet is generated directly, not converted. Use --skip-convert or --datagen-backend legacy."
        )
    return sorted(manifest["tables"])


def _conversion_outputs(pq_dir: Path, tables: list[str], results: dict[str, Any]) -> list[Path]:
    files = sorted(pq_dir.rglob("*.parquet"))
    if not tables or sorted(results) != tables or files != [pq_dir / f"{table}.parquet" for table in tables]:
        raise ValueError("Expected exactly one merged Parquet file per generated table")
    for path in files:
        result = results[path.stem]
        if result.errors or result.output_files != [path] or not path.is_file() or path.is_symlink():
            raise ValueError(f"Invalid conversion output for {path.stem}")
        size = path.stat().st_size
        if not size or size != result.output_size_bytes:
            raise ValueError(f"Empty or incomplete conversion output for {path.stem}")
    return files


def _run_worker(
    mode: str, bench: str, sf: float, data_dir: Path, pq_dir: Path, row_group_size: int, datagen_backend: str | None
) -> None:
    if mode == "verify_rows":
        manifest = json.loads((data_dir / "_datagen_manifest.json").read_text(encoding="utf-8"))
        _check_generated_rows(bench, sf, data_dir, manifest)
        print('RESULT:{"verified":true}')
        return

    if mode in {"generate", "inspect"}:
        from benchbox.utils.filesystem_flush import managed_flush_group

        data_dir.mkdir(parents=True, exist_ok=True)
        t0 = mono_time()
        instance = _make_benchmark(bench, sf, data_dir)
        target = instance._synthetic_gen if bench == "clickbench" else instance
        if mode == "inspect":
            print("RESULT:" + json.dumps(_generation_result(instance, bench, data_dir, datagen_backend)))
            return
        if datagen_backend is not None:
            bind_datagen_backend(target, datagen_backend, None)
        token = managed_flush_group.set(True)
        try:
            target.generate_data()
        finally:
            managed_flush_group.reset(token)
        dt = elapsed_seconds(t0)
        generator = getattr(target, "data_generator", target)
        if hasattr(generator, "uses_native_datagen"):
            backend = "native" if generator.uses_native_datagen else "legacy"
        else:
            backend = resolve_bound_backend(generator).name
        print("RESULT:" + json.dumps({"wall_s": round(dt, 4), "generator_backend": manifest_backend_name(backend)}))
        return

    if mode == "convert":
        from benchbox.core.runner.conversion import FormatConversionOrchestrator
        from benchbox.core.runner.runner import get_table_schemas_from_benchmark
        from benchbox.utils.format_converters.base import ConversionOptions

        instance = _make_benchmark(bench, sf, data_dir)
        manifest_path = data_dir / "_datagen_manifest.json"
        source_tables = _conversion_inputs(manifest_path)
        schemas = get_table_schemas_from_benchmark(instance)
        pq_dir.mkdir(parents=True, exist_ok=True)
        opts = ConversionOptions(
            compression="snappy",
            row_group_size=row_group_size,
            merge_shards=True,
            validate_row_count=True,
            output_dir=pq_dir,
        )
        orchestrator = FormatConversionOrchestrator()
        t0 = mono_time()
        res = orchestrator.convert_benchmark_tables(
            manifest_path=manifest_path,
            output_dir=data_dir,
            target_format="parquet",
            schemas=schemas,
            options=opts,
        )
        dt = elapsed_seconds(t0)
        pq_files = _conversion_outputs(pq_dir, source_tables, res)
        pq_bytes = sum(res[path.stem].output_size_bytes for path in pq_files)
        print(
            "RESULT:"
            + json.dumps(
                {
                    "wall_s": round(dt, 4),
                    "parquet_bytes": pq_bytes,
                    "parquet_sha256": {str(p.relative_to(pq_dir)): _sha256(p) for p in pq_files},
                    "converted_tables": source_tables,
                    "row_counts": {k: v.row_count for k, v in res.items()},
                    "row_groups": {k: v.metadata.get("row_groups") for k, v in res.items()},
                    "errors": [],
                }
            )
        )
        return

    if mode == "legacy_reference":
        _run_legacy_reference_worker(bench, sf, data_dir, pq_dir)
        return

    raise ValueError(f"Unknown worker mode: {mode}")


def _sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _parse_peak_rss_mib(stderr_text: str) -> float | None:
    mac_match = re.search(r"^\s*(\d+)\s+maximum resident set size", stderr_text, re.MULTILINE)
    if mac_match:
        return round(int(mac_match.group(1)) / (1024 * 1024), 2)
    linux_match = re.search(r"Maximum resident set size \(kbytes\):\s*(\d+)", stderr_text)
    if linux_match:
        return round(int(linux_match.group(1)) / 1024, 2)
    return None


_TERMINATION_SIGNALS = tuple(getattr(signal, name) for name in ("SIGTERM", "SIGHUP") if hasattr(signal, name))


def _spawn_worker(cmd: list[str]) -> subprocess.Popen[str]:
    return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)


@contextmanager
def _defer_spawn_interrupts() -> Iterator[None]:
    pending: list[int] = []
    previous = {}

    def defer(signum: int, frame: Any) -> None:
        pending.append(signum)

    try:
        if threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGINT, *_TERMINATION_SIGNALS):
                if signal.getsignal(sig) != signal.SIG_IGN:
                    previous[sig] = signal.signal(sig, defer)
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        if pending:
            signal.raise_signal(pending[0])


def run_step(
    mode: str,
    bench: str,
    sf: float,
    data_dir: Path,
    pq_dir: Path,
    timeout_s: int,
    *,
    row_group_size: int = 122_880,
    datagen_backend: str | None = None,
) -> dict[str, Any]:
    worker_cmd = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--worker-mode",
        mode,
        "--worker-benchmark",
        bench,
        "--worker-scale",
        str(sf),
        "--worker-data-dir",
        str(data_dir),
        "--worker-pq-dir",
        str(pq_dir),
        "--row-group-size",
        str(row_group_size),
    ]
    if datagen_backend is not None:
        worker_cmd.extend(("--worker-backend", datagen_backend))
    if mode not in {"inspect", "verify_rows"} and Path("/usr/bin/time").exists():
        cmd = ["/usr/bin/time", "-l" if sys.platform == "darwin" else "-v", *worker_cmd]
    else:
        cmd = worker_cmd
    t0 = mono_time()
    proc = None
    try:
        with _defer_spawn_interrupts():
            proc = _spawn_worker(cmd)
        stdout, stderr = proc.communicate(timeout=timeout_s)
    except BaseException as exc:
        if proc is not None:
            kill_process_group(proc)
            proc.wait()
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()
        if not isinstance(exc, subprocess.TimeoutExpired):
            raise
        return {"status": "capped_timeout", "timeout_s": timeout_s, "wall_s": round(elapsed_seconds(t0), 2)}
    dt = elapsed_seconds(t0)
    payload: dict[str, Any] = {
        "status": "ok" if proc.returncode == 0 else "error",
        "returncode": proc.returncode,
        "proc_wall_s": round(dt, 4),
        "peak_rss_mib": _parse_peak_rss_mib(stderr),
    }
    for line in stdout.splitlines():
        if line.startswith("RESULT:"):
            payload.update(json.loads(line[len("RESULT:") :]))
            break
    else:
        payload["status"] = "error"
    if proc.returncode != 0:
        payload["stderr_tail"] = stderr[-800:]
    if payload.get("errors"):
        payload["status"] = "error"
    if mode == "generate" and payload["status"] == "ok":
        measured = payload.get("generator_backend")
        if datagen_backend is not None and measured != datagen_backend:
            payload.update(status="error", stderr_tail=f"Expected {datagen_backend} generation, got {measured}")
            return payload
        inspection = run_step("inspect", bench, sf, data_dir, pq_dir, 300, datagen_backend=measured)
        if inspection["status"] != "ok":
            payload.update(status="error", inspection=inspection)
        else:
            for key in ("output_bytes", "file_count", "tables", "generator_backend", "source_sha256"):
                payload[key] = inspection[key]
    return payload


def _verify_generation(
    bench: str,
    sf: float,
    data_dir: Path,
    manifest: bytes,
    result: dict[str, Any],
    conversions: list[dict[str, Any]],
    timeout: int,
) -> None:
    (data_dir / "_datagen_manifest.json").write_bytes(manifest)
    verification = run_step("verify_rows", bench, sf, data_dir, data_dir, timeout)
    result["row_verification"] = verification
    if verification.get("status") != "ok" or not verification.get("verified"):
        result["status"] = "error"
        for conversion in conversions:
            if conversion["status"] == "ok":
                conversion["status"] = "invalid_input"


def _verify_except_all(ref_dir: Path, test_dir: Path) -> dict[str, Any]:
    import duckdb
    import pyarrow.parquet as pq

    conn = duckdb.connect(config={"memory_limit": "2GB", "threads": 2, "temp_directory": str(ref_dir / "spill")})
    try:
        ref_files = sorted(ref_dir.rglob("*.parquet"))
        test_files = sorted(test_dir.rglob("*.parquet"))
        if any(p.parent != ref_dir for p in ref_files) or any(p.parent != test_dir for p in test_files):
            return {"passed": False, "tables_checked": [], "mismatches": {"nested_parquet": 1}}
        ref_names = {f.name for f in ref_files}
        mismatches: dict[str, dict[str, Any]] = {}
        checked_tables: list[str] = []
        for test_file in test_files:
            if test_file.name not in ref_names:
                mismatches[test_file.stem] = {"missing_in_ref": 1}
        for ref_file in ref_files:
            table_name = ref_file.stem
            test_file = test_dir / ref_file.name
            if not test_file.exists():
                mismatches[table_name] = {"missing_in_test": 1}
                continue
            ref_schema = pq.read_schema(ref_file)
            test_schema = pq.read_schema(test_file)
            if ref_schema.names != test_schema.names or ref_schema.types != test_schema.types:
                mismatches[table_name] = {
                    "schema_mismatch": {
                        "ref": [(f.name, str(f.type)) for f in ref_schema],
                        "test": [(f.name, str(f.type)) for f in test_schema],
                    }
                }
                checked_tables.append(table_name)
                continue
            with pq.ParquetFile(ref_file) as reference, pq.ParquetFile(test_file) as measured:
                identical = True
                reference_rows = measured_rows = 0
                for left, right in zip_longest(reference.iter_batches(), measured.iter_batches()):
                    reference_rows += left.num_rows if left is not None else 0
                    measured_rows += right.num_rows if right is not None else 0
                    if identical and (left is None or right is None or not left.equals(right)):
                        identical = False
                if (
                    reference_rows != reference.metadata.num_rows
                    or measured_rows != measured.metadata.num_rows
                    or reference_rows != measured_rows
                ):
                    mismatches[table_name] = {"reference_rows": reference_rows, "measured_rows": measured_rows}
                    checked_tables.append(table_name)
                    continue
                if identical:
                    checked_tables.append(table_name)
                    continue
            ref_sql = str(ref_file).replace("'", "''")
            test_sql = str(test_file).replace("'", "''")
            left_diff = conn.execute(
                f"SELECT COUNT(*) FROM (SELECT * FROM read_parquet('{ref_sql}') EXCEPT ALL SELECT * FROM read_parquet('{test_sql}'))"
            ).fetchone()[0]
            right_diff = conn.execute(
                f"SELECT COUNT(*) FROM (SELECT * FROM read_parquet('{test_sql}') EXCEPT ALL SELECT * FROM read_parquet('{ref_sql}'))"
            ).fetchone()[0]
            checked_tables.append(table_name)
            if left_diff or right_diff:
                mismatches[table_name] = {"ref_minus_test": int(left_diff), "test_minus_ref": int(right_diff)}
        return {
            "passed": bool(ref_files) and not mismatches and len(checked_tables) == len(ref_files),
            "tables_checked": checked_tables,
            "mismatches": mismatches,
        }
    finally:
        conn.close()


def _summarize_runs(runs: list[dict[str, Any]]) -> dict[str, Any]:
    statuses = [r.get("status") for r in runs]
    if not statuses:
        overall_status = "skipped"
    elif all(s == "ok" for s in statuses):
        overall_status = "ok"
    else:
        overall_status = next((str(s) for s in statuses if s != "ok"), "error")
    ok_runs = [r for r in runs if r.get("status") == "ok"]
    walls = [r["wall_s"] for r in ok_runs if isinstance(r.get("wall_s"), (int, float))]
    rss_values = [r["peak_rss_mib"] for r in ok_runs if isinstance(r.get("peak_rss_mib"), (int, float))]
    return {
        "status": overall_status,
        "median_wall_s": round(statistics.median(walls), 4) if overall_status == "ok" and walls else None,
        "median_peak_rss_mib": round(statistics.median(rss_values), 2)
        if overall_status == "ok" and rss_values
        else None,
        "runs": runs,
    }


def _measurement_selection(parser: argparse.ArgumentParser, args: argparse.Namespace) -> tuple[list[float], list[str]]:
    scales = [float(x) for x in args.scales.split(",") if x.strip()]
    benches = [x.strip() for x in args.benchmarks.split(",") if x.strip()]
    if not benches or set(benches) - set(BENCHMARKS) or len(set(benches)) != len(benches):
        parser.error("--benchmarks must list distinct supported benchmarks")
    if not scales or len({f"{sf:g}" for sf in scales}) != len(scales) or args.repeats < 1:
        parser.error("specify distinct scales and a positive repeat count")
    if "tpcds" in benches:
        from benchbox.utils.tpcds_row_counts import TPCDS_SPEC_SCALES

        if any(sf not in (0.01, *TPCDS_SPEC_SCALES) for sf in scales):
            parser.error(f"TPC-DS measurements require independent reference counts: 0.01 or {TPCDS_SPEC_SCALES}")
    if {"tpch", "tpch_skew"}.intersection(benches) and any(sf not in _TPCH_LINEITEM_ROWS for sf in scales):
        parser.error(f"TPC-H measurements require independent reference counts: {tuple(_TPCH_LINEITEM_ROWS)}")
    return scales, benches


def _require_success(results: dict[str, Any], args: argparse.Namespace) -> None:
    failed = [
        f"{bench} {sf_key}"
        for sf_key, cells in results.items()
        for bench, cell in cells.items()
        if cell["generate"]["status"] != "ok"
        or (not args.skip_convert and cell["convert"]["status"] != "ok")
        or (args.verify_except_all and cell.get("except_all", {}).get("passed") is not True)
    ]
    if failed:
        sys.exit(f"Incomplete measurements: {', '.join(failed)}")


def _new_report(args: argparse.Namespace) -> dict[str, Any]:
    import duckdb
    import pyarrow

    return {
        "host": {
            "platform": platform.platform(),
            "machine": platform.machine(),
            "python": sys.version.split()[0],
            "pyarrow": pyarrow.__version__,
            "duckdb": duckdb.__version__,
            "cpus": os.cpu_count(),
        },
        "repeats": args.repeats,
        "row_group_size": args.row_group_size,
        "sf1_timeout_s": args.sf1_timeout,
        "sf10_timeout_s": args.sf10_timeout,
        "verification_timeout_s": args.verification_timeout,
        "results": {},
    }


def _record_cell(
    report: dict[str, Any],
    sf_key: str,
    bench: str,
    gen_runs: list[dict[str, Any]],
    conv_runs: list[dict[str, Any]],
    except_all_res: dict[str, Any] | None,
) -> None:
    gen_summary = _summarize_runs(gen_runs)
    conv_summary = _summarize_runs(conv_runs)
    entry: dict[str, Any] = {"generate": gen_summary, "convert": conv_summary}
    if except_all_res is not None:
        entry["except_all"] = except_all_res
    report["results"][sf_key][bench] = entry
    print(
        f"  gen={gen_summary['status']} med_wall={gen_summary['median_wall_s']}s med_rss={gen_summary['median_peak_rss_mib']}MiB | "
        f"conv={conv_summary['status']} med_wall={conv_summary['median_wall_s']}s med_rss={conv_summary['median_peak_rss_mib']}MiB"
        + (f" | except_all={except_all_res['passed']}" if except_all_res is not None else ""),
        flush=True,
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--worker-mode", default="")
    parser.add_argument("--worker-benchmark", default="")
    parser.add_argument("--worker-scale", type=float, default=1.0)
    parser.add_argument("--worker-data-dir", default="")
    parser.add_argument("--worker-pq-dir", default="")
    parser.add_argument("--scales", default="1.0,10.0")
    parser.add_argument("--benchmarks", default=",".join(BENCHMARKS))
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--sf1-timeout", type=int, default=300)
    parser.add_argument("--sf10-timeout", type=int, default=300)
    parser.add_argument("--verification-timeout", type=int, default=300, help="Seconds per untimed input scan")
    parser.add_argument("--row-group-size", type=int, default=122_880)
    parser.add_argument("--skip-convert", action="store_true")
    parser.add_argument(
        "--datagen-backend",
        choices=("legacy",),
        help="Conversion requires legacy delimited input. Use --skip-convert for native generation.",
    )
    parser.add_argument("--worker-backend", choices=("legacy", "benchbox-datagen"))
    parser.add_argument("--require-success", action="store_true")
    parser.add_argument("--reuse-generated", action="store_true")
    parser.add_argument("--verify-except-all", action="store_true")
    parser.add_argument("--out", default="")
    args = parser.parse_args()

    if args.worker_mode:
        _run_worker(
            args.worker_mode,
            args.worker_benchmark,
            args.worker_scale,
            Path(args.worker_data_dir),
            Path(args.worker_pq_dir),
            args.row_group_size,
            args.worker_backend,
        )
        return

    if args.verification_timeout < 1:
        parser.error("--verification-timeout must be positive")
    if args.skip_convert and args.verify_except_all:
        parser.error("--verify-except-all requires conversion")
    scales, benches = _measurement_selection(parser, args)
    out_path = Path(args.out) if args.out else None

    report = _new_report(args)
    _measure_cells(args, report, scales, benches, out_path)
    if out_path is not None:
        print(f"Wrote report to {out_path}", flush=True)
    else:
        print(json.dumps(report, indent=2), flush=True)
    if args.require_success:
        _require_success(report["results"], args)


def _compare_conversion(
    bench: str, sf: float, data_dir: Path, pq_dir: Path, timeout_s: int, manifest: bytes | None
) -> dict[str, Any]:
    if manifest is None:
        raise ValueError(f"Missing generation manifest for {bench}")
    (data_dir / "_datagen_manifest.json").write_bytes(manifest)
    with tempfile.TemporaryDirectory(dir=pq_dir.parent) as scratch:
        reference = Path(scratch) / "parquet"
        result = run_step("legacy_reference", bench, sf, data_dir, reference, timeout_s)
        if result.get("status") != "ok":
            return {"passed": False, "reference_error": result}
        return _verify_except_all(reference, pq_dir)


def _check_conversion_sources(directory: Path, generation: dict[str, Any], conversion: dict[str, Any]) -> None:
    for name, digest in generation["source_sha256"].items():
        path = directory / name
        if not path.is_file() or path.is_symlink() or _sha256(path) != digest:
            generation.update(status="error", changed_source=name)
            conversion.update(status="invalid_input", changed_source=name)
            return


def _measure_cells(
    args: argparse.Namespace, report: dict[str, Any], scales: list[float], benches: list[str], out_path: Path | None
) -> None:
    with tempfile.TemporaryDirectory(prefix="benchbox-datagen-measure-") as tmp_root_str:
        work_root = Path(tmp_root_str)
        for sf in scales:
            sf_key = f"sf{sf:g}"
            report["results"][sf_key] = {}
            timeout_s = args.sf1_timeout if sf <= 1.0 else args.sf10_timeout
            for bench in benches:
                print(f"=== {bench} {sf_key} (repeats={args.repeats}, cap={timeout_s}s) ===", flush=True)
                gen_runs: list[dict[str, Any]] = []
                conv_runs: list[dict[str, Any]] = []
                comparisons = []

                shared_data_dir = work_root / f"{bench}_{sf_key}_shared"
                manifest_backup: bytes | None = None

                if args.reuse_generated:
                    gen_res = run_step(
                        "generate",
                        bench,
                        sf,
                        shared_data_dir,
                        work_root / "unused",
                        timeout_s,
                        datagen_backend=args.datagen_backend,
                    )
                    gen_runs.append(gen_res)
                    manifest_file = shared_data_dir / "_datagen_manifest.json"
                    if manifest_file.exists():
                        manifest_backup = manifest_file.read_bytes()

                for rep in range(args.repeats):
                    if args.reuse_generated:
                        data_dir = shared_data_dir
                        if manifest_backup is not None:
                            (data_dir / "_datagen_manifest.json").write_bytes(manifest_backup)
                        gen_ok = gen_runs[0].get("status") == "ok"
                    else:
                        data_dir = work_root / f"{bench}_{sf_key}_r{rep}_data"
                        gen_res = run_step(
                            "generate",
                            bench,
                            sf,
                            data_dir,
                            work_root / "unused",
                            timeout_s,
                            datagen_backend=args.datagen_backend,
                        )
                        gen_runs.append(gen_res)
                        gen_ok = gen_res.get("status") == "ok"

                    if gen_ok and not args.reuse_generated:
                        manifest_backup = (data_dir / "_datagen_manifest.json").read_bytes()
                    if gen_ok and not args.skip_convert:
                        pq_dir = work_root / f"{bench}_{sf_key}_r{rep}_pq"
                        conv_res = run_step(
                            "convert",
                            bench,
                            sf,
                            data_dir,
                            pq_dir,
                            timeout_s,
                            row_group_size=args.row_group_size,
                        )
                        conv_runs.append(conv_res)
                        _check_conversion_sources(data_dir, gen_runs[-1], conv_res)
                        if args.verify_except_all and conv_res.get("status") == "ok":
                            comparison = _compare_conversion(bench, sf, data_dir, pq_dir, timeout_s, manifest_backup)
                            comparisons.append({"repeat": rep, **comparison})
                            if not comparison["passed"]:
                                conv_res["status"] = "parity_failed"
                        shutil.rmtree(pq_dir, ignore_errors=True)

                    if gen_runs[-1]["status"] == "ok" and (not args.reuse_generated or rep == args.repeats - 1):
                        if manifest_backup is None:
                            raise ValueError(f"Missing generation manifest for {bench}")
                        affected = conv_runs if args.reuse_generated else conv_runs[-1:]
                        _verify_generation(
                            bench, sf, data_dir, manifest_backup, gen_runs[-1], affected, args.verification_timeout
                        )
                    if not args.reuse_generated:
                        shutil.rmtree(data_dir, ignore_errors=True)

                shutil.rmtree(shared_data_dir, ignore_errors=True)
                parity = None
                if args.verify_except_all:
                    parity = {
                        "passed": len(comparisons) == args.repeats and all(c["passed"] for c in comparisons),
                        "runs": comparisons,
                    }
                _record_cell(report, sf_key, bench, gen_runs, conv_runs, parity)
                if out_path is not None:
                    out_path.write_text(json.dumps(report, indent=2), encoding="utf-8")


def _terminate(signum: int, frame: Any) -> None:
    raise SystemExit(128 + signum)


def _install_termination_handlers() -> None:
    for sig in _TERMINATION_SIGNALS:
        if signal.getsignal(sig) != signal.SIG_IGN:
            signal.signal(sig, _terminate)


if __name__ == "__main__":
    _install_termination_handlers()
    main()
