from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from benchbox.core.expected_results.row_count_references import (
    KIND_ENGINE_AGREEMENT,
    QUERY_IDS,
    SCHEMA_VERSION,
    write_reference,
)
from benchbox.utils.datagen_backend import manifest_backend_name, resolve_datagen_backend
from benchbox.utils.datagen_contract_registry import ENTRIES_FIELD, PURPOSE_FRESHNESS, PURPOSE_REFERENCE
from benchbox.utils.datagen_version import generator_binary_digest, manifest_datagen_is_current

REFERENCE_ENGINES = ("duckdb", "datafusion")
MANIFEST_NAME = "_datagen_manifest.json"
CHECKSUM_ALGORITHM = (
    "sha256 over each table's decompressed shards in natural shard order, then over table name and digest; "
    "the dbgen_version table is excluded because it records the generation time"
)
VOLATILE_TABLES = frozenset({"dbgen_version"})
_NUMBER = re.compile(r"\d+")

CountQuery = Callable[[str], int]


def scale_tag(scale_factor: float) -> str:
    return f"{scale_factor:g}".replace(".", "")


def engine_versions() -> dict[str, str]:
    import datafusion
    import duckdb

    return {"duckdb": duckdb.__version__, "datafusion": datafusion.__version__}


def _loader_revision() -> str:
    import benchbox

    assert benchbox.__file__ is not None
    package = Path(benchbox.__file__).resolve().parent
    digest = hashlib.sha256()
    for path in sorted(path for path in package.rglob("*") if path.suffix in {".py", ".yaml", ".yml", ".sql", ".json"}):
        digest.update(path.relative_to(package).as_posix().encode())
        digest.update(b"\0")
        with path.open("rb") as source:
            digest.update(hashlib.file_digest(source, "sha256").digest())
    return digest.hexdigest()


def evidence_cache_path(work_dir: Path, roots: Mapping[str, Path]) -> Path:
    load_ids = json.dumps({engine: root.name for engine, root in roots.items()}, sort_keys=True)
    return work_dir / f"query-evidence-{hashlib.sha256(load_ids.encode()).hexdigest()}.json"


def _load_checksums(
    root: Path, platform: str, benchmark: str, scale_factor: float, backend: str, backend_version: str | None
) -> dict[str, Any] | None:
    databases = list((root / "databases").glob(f"*/*.{platform}"))
    manifests = list((root / "datagen").glob(f"*/{MANIFEST_NAME}"))
    if len(databases) != 1 or len(manifests) != 1:
        return None
    manifest_path = manifests[0]
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if (
            isinstance(manifest, dict)
            and manifest.get("benchmark") == benchmark
            and manifest.get("scale_factor") == scale_factor
            and manifest_backend_name(manifest.get("generator_backend") or "legacy") == manifest_backend_name(backend)
            and manifest_datagen_is_current(manifest, benchmark, expected_backend=backend)
            and (backend != "legacy" or manifest.get("generator_binary_sha256") == generator_binary_digest(benchmark))
        ):
            database = databases[0]
            if platform == "duckdb" and database.with_suffix(".duckdb.wal").exists():
                return None
            files = sorted(database.glob("*.parquet")) if platform == "datafusion" else [database]
            if not files or not manifest.get("tables"):
                return None
            engine_files = {}
            for path in files:
                with path.open("rb") as stream:
                    engine_files[path.name] = hashlib.file_digest(stream, "sha256").hexdigest()
            return {"source": data_checksum(manifest_path.parent)["sha256"], "engine_files": engine_files}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    return None


def _run_load(command: list[str], root: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command, cwd=str(root), env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False
    )


def load_engine(
    work_dir: Path, platform: str, benchmark: str, scale_factor: float, *, backend: str | None = None
) -> Path:
    selection = resolve_datagen_backend(benchmark, requested=backend, scale_factor=scale_factor)
    cache_dir = (work_dir / platform).resolve()
    cache_dir.mkdir(parents=True, exist_ok=True)
    receipt_path = cache_dir / "reference-load.json"
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    command = [
        sys.executable,
        "-m",
        "benchbox.cli.main",
        "run",
        "--platform",
        platform,
        "--benchmark",
        benchmark,
        "--scale",
        str(scale_factor),
        "--phases",
        "generate,load",
        "--non-interactive",
        *(("--datagen-backend", backend, "--compression", "none") if backend is not None else ()),
    ]
    inputs = [command[1:], engine_versions()[platform], _loader_revision()]
    if receipt_path.is_file():
        try:
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            receipt = {}
        if isinstance(receipt, dict) and receipt.get("inputs") == inputs and isinstance(receipt.get("directory"), str):
            root = cache_dir / Path(receipt["directory"]).name
            checksums = _load_checksums(
                root, platform, benchmark, scale_factor, selection.backend, selection.backend_version
            )
            if checksums is not None and checksums == receipt.get("checksums"):
                return root

    root = Path(tempfile.mkdtemp(prefix="load-", dir=cache_dir))
    env["BENCHBOX_OUTPUT_DIR"] = str(root)
    print(f"Running: {' '.join(command[3:])} (output {root})", file=sys.stderr, flush=True)
    proc = _run_load(command, root, env)
    if proc.returncode != 0:
        sys.stderr.write(proc.stdout[-4000:])
        sys.stderr.write(proc.stderr[-4000:])
        raise SystemExit(f"{platform} {benchmark} SF {scale_factor} load failed (exit {proc.returncode})")
    checksums = _load_checksums(root, platform, benchmark, scale_factor, selection.backend, selection.backend_version)
    if checksums is None:
        raise SystemExit(
            f"{platform} {benchmark} SF {scale_factor:g}: load did not produce current {selection.backend} data"
        )
    pending_receipt = root / receipt_path.name
    pending_receipt.write_text(
        json.dumps({"inputs": inputs, "directory": root.name, "checksums": checksums}), encoding="utf-8"
    )
    pending_receipt.replace(receipt_path)
    return root


def load_engines(work_dir: Path, benchmark: str, scale_factor: float, backend: str) -> dict[str, Path]:
    return {
        engine: load_engine(work_dir, engine, benchmark, scale_factor, backend=backend) for engine in REFERENCE_ENGINES
    }


def datagen_directory(root: Path) -> Path:
    manifests = sorted((root / "datagen").glob(f"*/{MANIFEST_NAME}"))
    if len(manifests) != 1:
        raise SystemExit(f"expected exactly one data manifest under {root / 'datagen'}, found {len(manifests)}")
    return manifests[0].parent


def _shard_order(name: str) -> tuple[tuple[int, ...], str]:
    return tuple(int(number) for number in _NUMBER.findall(name)), name


def _stream_bytes(path: Path):
    if path.suffix == ".zst":
        import zstandard

        try:
            with path.open("rb") as handle, zstandard.ZstdDecompressor().stream_reader(handle) as reader:
                while chunk := reader.read(1 << 20):
                    yield chunk
        except zstandard.ZstdError as exc:
            raise OSError(f"Cannot decompress reference shard {path}") from exc
    else:
        with path.open("rb") as handle:
            while chunk := handle.read(1 << 20):
                yield chunk


def data_checksum(datagen: Path) -> dict[str, Any]:
    manifest = json.loads((datagen / MANIFEST_NAME).read_text(encoding="utf-8"))
    tables: dict[str, str] = {}
    for table, spec in sorted(manifest["tables"].items()):
        if table in VOLATILE_TABLES:
            continue
        entries = spec if isinstance(spec, list) else [entry for group in spec["formats"].values() for entry in group]
        files = sorted((entry["path"] for entry in entries), key=_shard_order)
        if len({(datagen / name).resolve() for name in files}) != len(files):
            raise ValueError(f"Duplicate reference shard for {table}")
        digest = hashlib.sha256()
        for name in files:
            for chunk in _stream_bytes(datagen / name):
                digest.update(chunk)
        tables[table] = digest.hexdigest()
    total = hashlib.sha256()
    for table, digest in tables.items():
        total.update(f"{table}\0{digest}\n".encode())
    return {"algorithm": CHECKSUM_ALGORITHM, "sha256": total.hexdigest(), "tables": tables}


def generator_identity(benchmark: str, data_generator: str, query_generator: str, datagen: Path) -> dict[str, Any]:
    from benchbox.core.expected_results.query_generation import current_query_generation_stamp

    data_stamp = generator_stamp(datagen)
    query_generation = current_query_generation_stamp(benchmark)
    if query_generation is not None and ENTRIES_FIELD in query_generation:
        query_generation["native_generator_version"] = data_stamp["generator_backend_version"]
    return {
        "data_generator": data_generator,
        "query_generator": query_generator,
        "data_stamp": data_stamp,
        "query_generation": query_generation,
    }


NATIVE_STAMP_KEYS = (
    "data_generation_version",
    "base_constants_hash",
    "benchmark_datagen_version",
    "generator_backend",
    "generator_backend_version",
)
LEGACY_STAMP_KEYS = ("generator_version", "data_generation_version", "generator_binary_sha256", "base_constants_hash")


def generator_stamp(datagen: Path) -> dict[str, Any]:
    manifest = json.loads((datagen / MANIFEST_NAME).read_text(encoding="utf-8"))
    keys = NATIVE_STAMP_KEYS if manifest.get("generator_backend") else LEGACY_STAMP_KEYS
    stamp = {key: manifest[key] for key in keys if key in manifest}
    if ENTRIES_FIELD in manifest:
        stamp[ENTRIES_FIELD] = {PURPOSE_REFERENCE: manifest[ENTRIES_FIELD][PURPOSE_FRESHNESS]}
    return stamp


FetchRows = Callable[[str], list[tuple[Any, ...]]]


def _duckdb_parquet_sql(table: str, files: list[Path]) -> str:
    quoted_table = table.replace('"', '""')
    quoted_files = ", ".join("'" + str(path).replace("'", "''") + "'" for path in files)
    return f'CREATE VIEW "{quoted_table}" AS SELECT * FROM read_parquet([{quoted_files}])'


def _open_engines(
    root_by_engine: Mapping[str, Path], *, materialize: bool, parquet_sources: Mapping[str, list[Path]] | None = None
) -> tuple[dict[str, Callable[[str], Any]], Callable[[], None]]:
    import duckdb
    from datafusion import RuntimeEnvBuilder, SessionConfig, SessionContext

    runners: dict[str, Callable[[str], Any]] = {}
    closers: list[Callable[[], None]] = []
    if "duckdb" in root_by_engine or parquet_sources:
        if parquet_sources:
            spill_dir = next(iter(parquet_sources.values()))[0].parent / "duckdb.spill"
            connection = duckdb.connect(
                ":memory:",
                config={
                    "memory_limit": "3GiB",
                    "threads": 2,
                    "temp_directory": str(spill_dir),
                },
            )
            for table, files in parquet_sources.items():
                connection.execute(_duckdb_parquet_sql(table, files))
        else:
            database = next((root_by_engine["duckdb"] / "databases").glob("*/*.duckdb"))
            connection = duckdb.connect(
                str(database),
                read_only=True,
                config={
                    "memory_limit": "3GiB",
                    "threads": 2,
                    "temp_directory": str(database.with_suffix(".spill")),
                },
            )
        runners["duckdb"] = (
            (lambda sql: connection.execute(sql).fetchall())
            if materialize
            else (lambda sql: len(connection.execute(sql).fetchall()))
        )
        closers.append(connection.close)
    if "datafusion" in root_by_engine or parquet_sources:
        if parquet_sources:
            directory = next(iter(parquet_sources.values()))[0].parent
        else:
            directory = next((root_by_engine["datafusion"] / "databases").glob("*/*.datafusion"))
            parquet_sources = {path.stem: [path] for path in sorted(directory.glob("*.parquet"))}
        runtime = RuntimeEnvBuilder().with_fair_spill_pool(4 * 1024**3).with_temp_file_path(directory.parent)
        context = SessionContext(SessionConfig().with_target_partitions(2), runtime)
        for table, files in parquet_sources.items():
            if len(files) == 1:
                context.register_parquet(table, str(files[0]))
            else:
                import pyarrow.dataset as ds

                context.register_dataset(table, ds.dataset(files, format="parquet"))
        runners["datafusion"] = (
            (lambda sql: [tuple(row.values()) for batch in context.sql(sql).collect() for row in batch.to_pylist()])
            if materialize
            else (lambda sql: sum(batch.num_rows for batch in context.sql(sql).collect()))
        )

    def close_all() -> None:
        for close in closers:
            close()

    return runners, close_all


def open_counters(
    root_by_engine: Mapping[str, Path], *, parquet_sources: Mapping[str, list[Path]] | None = None
) -> tuple[dict[str, CountQuery], Callable[[], None]]:
    return _open_engines(root_by_engine, materialize=False, parquet_sources=parquet_sources)


def open_fetchers(root_by_engine: Mapping[str, Path]) -> tuple[dict[str, FetchRows], Callable[[], None]]:
    return _open_engines(root_by_engine, materialize=True)


def count_cache_key(engine: str, data_sha256: str, sql: str, label: str, query_id: str) -> str:
    version = engine_versions()[engine]
    return f"{engine}|{version}|{data_sha256}|{hashlib.sha256(sql.encode()).hexdigest()}|{label}|{query_id}"


def counts_for_stream(
    counters: Mapping[str, CountQuery],
    cache: dict[str, int],
    cache_path: Path,
    engine: str,
    label: str,
    query_ids: tuple[str, ...],
    sql_for: Callable[[str, str], str],
    *,
    data_sha256: str,
) -> dict[str, int]:
    counts: dict[str, int] = {}
    for query_id in query_ids:
        sql = sql_for(query_id, engine)
        key = count_cache_key(engine, data_sha256, sql, label, query_id)
        if key not in cache:
            cache[key] = counters[engine](sql)
            cache_path.write_text(json.dumps(cache, indent=1), encoding="utf-8")
            print(f"{engine} {label} Q{query_id}: {cache[key]}", file=sys.stderr, flush=True)
        counts[query_id] = cache[key]
    return counts


def load_cache(path: Path) -> dict[str, int]:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def agree(
    label: str, query_ids: tuple[str, ...], counts_by_engine: Mapping[str, Mapping[str, int]]
) -> tuple[dict[str, int], list[str]]:
    agreed: dict[str, int] = {}
    disagreements: list[str] = []
    for query_id in query_ids:
        observed = {engine: counts[query_id] for engine, counts in counts_by_engine.items()}
        if len(set(observed.values())) != 1:
            disagreements.append(f"{label} Q{query_id}: {observed}")
        else:
            agreed[query_id] = next(iter(observed.values()))
    return agreed, disagreements


def report_disagreements(benchmark: str, scale_factor: float, disagreements: list[str], report_path: Path) -> None:
    lines = [f"{benchmark} SF {scale_factor:g}: engines disagree on {len(disagreements)} query/queries", *disagreements]
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    raise SystemExit("\n".join(lines))


def build_payload(
    *,
    benchmark: str,
    scale_factor: float,
    streams: Mapping[int, dict[str, Any]],
    versions: Mapping[str, str],
    generator: dict[str, Any],
    checksum: dict[str, Any],
    agreement: dict[str, Any],
    regenerate: str,
    answer_set_check: dict[str, Any] | None = None,
    integrity: dict[str, Any] | None = None,
) -> dict[str, Any]:
    provenance: dict[str, Any] = {
        "generator": generator,
        "data_checksum": checksum,
        "engines": {engine: versions[engine] for engine in REFERENCE_ENGINES},
        "generated_on": datetime.datetime.now(datetime.timezone.utc).date().isoformat(),
        "agreement": agreement,
        "regenerate": regenerate,
    }
    if answer_set_check is not None:
        provenance["answer_set_check"] = answer_set_check
    return {
        "schema_version": SCHEMA_VERSION,
        "benchmark": benchmark,
        "scale_factor": float(scale_factor),
        "reference_kind": KIND_ENGINE_AGREEMENT,
        "streams": {str(stream): dict(entry) for stream, entry in sorted(streams.items())},
        "provenance": provenance,
        **({"integrity": integrity} if integrity is not None else {}),
    }


def agreement_record(benchmark: str, stream_ids: list[int], extra: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "result": "identical",
        "engines": list(REFERENCE_ENGINES),
        "streams": stream_ids,
        "queries_per_stream": len(QUERY_IDS[benchmark]),
        "rule": "every query on every stream returned the same row count on every listed engine, on data with one checksum",
        **(extra or {}),
    }


def write(payload: dict[str, Any]) -> Path:
    return write_reference(payload)
