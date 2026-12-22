from __future__ import annotations

import argparse
import hashlib
import importlib
import importlib.metadata
import json
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from benchbox._vendor import sqlglot
from benchbox.core.dataframe.capabilities import OFFICIAL_QUALIFICATION, estimate_memory_required
from benchbox.core.qualification.execution import cursor_executor
from benchbox.core.tpcds.qualification.classification import gate
from benchbox.core.tpcds.qualification.library import (
    STATEMENTS,
    evaluate_statement,
    parameter_hash,
    prepare_inputs,
    sha256,
    statement_number,
)
from benchbox.core.tpcds.qualification.row_evidence import (
    describe_error,
    evidence_path,
    withhold_values,
    write_rows,
)
from benchbox.utils.clock import elapsed_seconds, mono_time
from benchbox.utils.process_group import kill_process_group

_ENGINES = {
    "polars": ("benchbox.platforms.dataframe.polars_df", "PolarsDataFrameAdapter", "expression"),
    "pandas": ("benchbox.platforms.dataframe.pandas_df", "PandasDataFrameAdapter", "pandas"),
    "datafusion": ("benchbox.platforms.dataframe.datafusion_df", "DataFusionDataFrameAdapter", "expression"),
}


def measured_floor(engine: str, max_rss_bytes: int) -> dict[str, Any] | None:
    measured = estimate_memory_required("tpcds", 1.0, engine, workload=OFFICIAL_QUALIFICATION).measured
    if measured is None or measured.peak_bytes <= max_rss_bytes:
        return None
    return {
        "required_bytes": measured.peak_bytes,
        "cap_bytes": max_rss_bytes,
        "measurement": {"run_id": measured.run_id, "date": measured.date},
    }


def _qualifiable_engines(output_dir: Path, max_rss_bytes: int) -> Iterator[str]:
    qualified = False
    for engine in _ENGINES:
        floor = measured_floor(engine, max_rss_bytes)
        if floor is None:
            qualified = True
            yield engine
            continue
        emit(output_dir / f"{engine}.jsonl", {"event": "not_qualified", "engine": engine, **floor})
        emit(
            output_dir / "summary.jsonl",
            {"event": "engine_result", "engine": engine, "status": "not_qualified", "completed": 0, **floor},
        )
    if not qualified:
        raise ValueError("No engine qualified under the memory cap")


def emit(path: Path, event: dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(event, default=str, allow_nan=False) + "\n")
        stream.flush()


def _bundled_sqlglot_identity() -> str:
    from benchbox import _vendor

    pin = json.loads(Path(_vendor.__file__).with_name("sqlglot.json").read_text(encoding="utf-8"))
    return f"{pin['version']}+{pin['fork_sha'][:12]}.{pin['sha256'][:12]}"


def prepare(answers_dir: Path) -> dict[str, Any]:
    prepared = prepare_inputs(answers_dir, "duckdb")
    specification = Path(__file__).parents[4] / "_sources/tpc-ds/specification/specification_4.0.0.pdf"
    if sha256(specification) != prepared["specification_audit"]["pdf_sha256"]:
        raise ValueError("Qualification specification hash differs")
    return {
        **prepared,
        "source_head": subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
        "dependencies": {
            **{
                name: importlib.metadata.version(name)
                for name in ("duckdb", "polars", "pandas", "datafusion", "pyarrow")
            },
            "sqlglot": sqlglot.__version__,
            "benchbox-sqlglot": _bundled_sqlglot_identity(),
        },
    }


def _table_paths(value: Any) -> list[Path]:
    return [Path(path) for path in (value if isinstance(value, list) else [value])]


def _verify_prepared_generator(generator: dict[str, Any], data_dir: Path) -> None:
    from benchbox.utils.datagen_manifest import read_source_generator

    generated_backend, generated_version = read_source_generator(data_dir)
    if (generated_backend or "legacy") != generator["backend"] or (
        generator["version"] is not None and generated_version != generator["version"]
    ):
        raise ValueError(
            f"Qualification data came from {generated_backend} {generated_version}, "
            f"not the prepared {generator['backend']} {generator['version']}"
        )


def _loaded_table_names(backend: str) -> list[str]:
    from benchbox.core.tpcds.schema.registry import TABLES
    from benchbox.core.tpcds.schema.tables import DBGEN_VERSION
    from benchbox.utils.datagen_backend import backend_omits_dbgen_version

    omit_dbgen_version = backend_omits_dbgen_version(backend)
    return [table.name for table in TABLES if not (omit_dbgen_version and table.name == DBGEN_VERSION.name)]


def _table_data_hashes(benchmark: Any, data_dir: Path, data_hashes: dict[str, str]) -> dict[str, dict[str, str]]:
    from benchbox.core.tpcds.schema.registry import TABLES
    from benchbox.core.tpcds.schema.tables import DBGEN_VERSION

    table_data_hashes = {}
    for table in (table for table in TABLES if table.name != DBGEN_VERSION.name):
        if table.name not in benchmark.tables:
            raise ValueError(f"Missing qualification schema table: {table.name}")
        table_paths = _table_paths(benchmark.tables[table.name])
        if not table_paths:
            raise ValueError(f"Empty qualification schema table: {table.name}")
        keys = [path.resolve().relative_to(data_dir.resolve()).as_posix() for path in table_paths]
        table_data_hashes[table.name] = {key: data_hashes[key] for key in keys}
    return table_data_hashes


def load_inputs(
    data_dir: Path, generator: dict[str, Any], label: str
) -> tuple[Any, Any, dict[str, str], dict[str, dict[str, str]]]:
    from benchbox.core.equivalence.builders.base import _load_duckdb_cell
    from benchbox.tpcds import TPCDS

    for binary in generator["binaries"].values():
        if sha256(Path(binary["path"])) != binary["sha256"]:
            raise ValueError("Input binary changed after qualification preflight")
    benchmark = TPCDS(scale_factor=1.0, output_dir=data_dir, compress_data=False)
    generated = benchmark.generate_data()
    _verify_prepared_generator(generator, data_dir)
    data_hashes = {}
    paths = [path for group in generated for path in _table_paths(group)]
    for path in sorted(paths, key=str):
        key = path.resolve().relative_to(data_dir.resolve()).as_posix()
        if key in data_hashes:
            raise ValueError(f"Duplicate qualification data path: {key}")
        data_hashes[key] = sha256(path)
    if not data_hashes:
        raise ValueError("Qualification data inventory is empty")
    table_data_hashes = _table_data_hashes(benchmark, data_dir, data_hashes)
    connection = _load_duckdb_cell(benchmark, data_dir, _loaded_table_names(generator["backend"]), label=label)
    connection.execute("SET threads = 2")
    connection.execute("SET memory_limit = '2GB'")
    return connection, benchmark, data_hashes, table_data_hashes


def worker(job: Path, engine: str, events: Path, data_dir: Path, private_dir: Path) -> int:
    from benchbox.core.equivalence.dataframe_surface import materialize_rows
    from benchbox.core.tpcds.dataframe_queries import TPCDS_DATAFRAME_QUERIES
    from benchbox.core.tpcds.dataframe_queries.parameter_adapters import ADAPTERS, ParameterBinding
    from benchbox.core.tpcds.dataframe_queries.production_binding import bind_queries

    prepared = json.loads(job.read_text(encoding="utf-8"))
    generator = prepared["generator"]
    connection, benchmark, data_hashes, table_data_hashes = load_inputs(data_dir, generator, "TPC-DS qualification")
    table_keys = {key for files in table_data_hashes.values() for key in files}
    metadata_hashes = {key: value for key, value in data_hashes.items() if key not in table_keys}
    execute = cursor_executor(connection)
    module, name, family = _ENGINES[engine]
    adapter = getattr(importlib.import_module(module), name)()
    context = adapter.load_benchmark_into_context(benchmark, data_dir, scale_factor=1.0)
    emit(
        events,
        {
            "event": "loaded",
            "engine": engine,
            "data_sha256": data_hashes,
            "table_data_sha256": table_data_hashes,
            "generator_metadata_sha256": metadata_hashes,
            "duckdb_null_order": connection.execute("SELECT current_setting('default_null_order')").fetchone()[0],
        },
    )
    failed = False
    try:
        for query in STATEMENTS:
            emit(events, {"event": "query_start", "engine": engine, "query": query})
            started = mono_time()
            try:
                number = statement_number(query)
                values = prepared["parameters"]["values"][str(number)]
                binding = ParameterBinding(
                    number, 1.0, None, 0, generator["binaries"]["dsqgen"]["sha256"], values, ADAPTERS[number](values)
                )
                registry_id = f"Q{number}" + ("b" if query.endswith("b") else "")
                definition = bind_queries([TPCDS_DATAFRAME_QUERIES.get_or_raise(registry_id)], {number: binding})[0]
                sql = prepared["sql"][query]
                columns, reference = execute(sql)
                candidate = materialize_rows(definition.get_impl_for_family(family)(context))
                rows_sha256 = write_rows(evidence_path(private_dir, engine, query), candidate)
                evaluation = evaluate_statement(query, sql, columns, reference, prepared["answers"][query], candidate)
                parity = evaluation["parity"]
                comparisons = evaluation["comparisons"]
                status = evaluation["status"]
                classification = evaluation["classification"]
                nonempty = evaluation["nonempty"]
                types = evaluation["sql_types"]
                verdict = gate(query, status, parity, classification, nonempty)
                failed |= verdict["status"] == "fail"
                withhold_values(evaluation, columns)
                emit(
                    events,
                    {
                        "event": "query_result",
                        "engine": engine,
                        "query": query,
                        "sql_types": types,
                        "sql_sha256": hashlib.sha256(sql.encode()).hexdigest(),
                        "parameters": values,
                        "parameter_hash": parameter_hash(values),
                        "df_parameters": binding.parameters,
                        "elapsed_seconds": elapsed_seconds(started),
                        "dataframe_to_sql": parity,
                        "rows_sha256": rows_sha256,
                        "official_files": comparisons,
                        "status": status,
                        "sql_nonempty": nonempty,
                        "printed_classification": classification,
                        "gate": verdict,
                    },
                )
            except Exception as exc:
                failed = True
                emit(
                    events,
                    {
                        "event": "query_result",
                        "engine": engine,
                        "query": query,
                        "status": "error",
                        "error": describe_error(exc),
                        "elapsed_seconds": elapsed_seconds(started),
                        "gate": {"status": "fail", "failures": ["execution_error"]},
                    },
                )
    finally:
        connection.close()
    return int(failed)


def supervise(
    command: list[str],
    events: Path,
    log: Path,
    query_seconds: float,
    overall_seconds: float,
    max_rss_bytes: int = 6 * 1024**3,
) -> int:
    started = mono_time()
    deadline = started + overall_seconds
    offset = 0
    active: str | None = None
    import psutil

    peak_rss = 0
    with log.open("w", encoding="utf-8") as output:
        process = subprocess.Popen(command, stdout=output, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            while process.poll() is None:
                try:
                    owned = psutil.Process(process.pid)
                    rss = sum(member.memory_info().rss for member in [owned, *owned.children(recursive=True)])
                    peak_rss = max(peak_rss, rss)
                    if rss > max_rss_bytes:
                        emit(events, {"event": "memory_limit", "status": "error", "rss_bytes": rss})
                        _kill_worker(process)
                        return 1
                except psutil.NoSuchProcess:
                    pass
                if events.exists():
                    with events.open(encoding="utf-8") as stream:
                        stream.seek(offset)
                        while True:
                            position = stream.tell()
                            line = stream.readline()
                            if not line.endswith("\n"):
                                stream.seek(position)
                                break
                            event = json.loads(line)
                            if event["event"] == "query_start":
                                active = event["query"]
                                deadline = min(started + overall_seconds, mono_time() + query_seconds)
                            elif event["event"] == "query_result":
                                active = None
                                deadline = started + overall_seconds
                        offset = stream.tell()
                if mono_time() >= deadline:
                    emit(events, {"event": "timeout", "query": active, "status": "error"})
                    _kill_worker(process)
                    return 1
                time.sleep(0.1)
            emit(events, {"event": "worker_exit", "returncode": process.returncode, "peak_rss_bytes": peak_rss})
            return process.returncode
        finally:
            if process.poll() is None:
                _kill_worker(process)


def _kill_worker(process: subprocess.Popen[Any]) -> None:
    kill_process_group(process)
    process.wait()


def _secure_private_dir(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    if args.preflight_only or args.prepare_worker:
        return
    private_dir: Path | None = args.private_dir
    if private_dir is None or private_dir.resolve().is_relative_to(args.output_dir.resolve()):
        parser.error("A private row directory outside the output directory is required")
    private_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    private_dir.chmod(0o700)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--answers-dir", type=Path)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--private-dir", type=Path)
    parser.add_argument("--query-seconds", type=float, default=120)
    parser.add_argument("--overall-seconds", type=float, default=1200)
    parser.add_argument("--max-rss-gib", type=float, default=6)
    parser.add_argument("--preflight-only", action="store_true")
    parser.add_argument("--worker", choices=tuple(_ENGINES))
    parser.add_argument("--prepare-worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if not (0 < args.query_seconds <= 1200 and 0 < args.overall_seconds <= 1200):
        parser.error("Query and overall bounds must be positive and at most 1200 seconds")
    if not 0 < args.max_rss_gib <= 9:
        parser.error("Resident memory bound must be positive and at most 9 GiB")
    args.output_dir.mkdir(parents=True, exist_ok=True)
    _secure_private_dir(parser, args)
    if args.worker:
        return worker(
            args.output_dir / "inputs.json",
            args.worker,
            args.output_dir / f"{args.worker}.jsonl",
            args.output_dir / "data",
            args.private_dir,
        )
    private = args.output_dir / "cache"
    private.mkdir(exist_ok=True)
    os.environ["BENCHBOX_CACHE_DIR"] = str(private.resolve())
    os.environ["XDG_CACHE_HOME"] = str(private.resolve())
    started = mono_time()
    try:
        if not args.prepare_worker:
            if (args.output_dir / "inputs.json").exists() or (args.output_dir / "summary.jsonl").exists():
                raise ValueError("Qualification output directory must be fresh")
            emit(
                args.output_dir / "summary.jsonl",
                {
                    "event": "limits",
                    "query_seconds": args.query_seconds,
                    "overall_seconds": args.overall_seconds,
                    "max_rss_bytes": int(args.max_rss_gib * 1024**3),
                },
            )
            command = [
                sys.executable,
                "-m",
                "benchbox.core.tpcds.qualification.runner",
                "--prepare-worker",
                "--output-dir",
                str(args.output_dir),
            ]
            if args.answers_dir is not None:
                command.extend(["--answers-dir", str(args.answers_dir)])
            result = supervise(
                command,
                args.output_dir / "summary.jsonl",
                args.output_dir / "preflight.log",
                args.query_seconds,
                args.overall_seconds,
                int(args.max_rss_gib * 1024**3),
            )
            if result or not (args.output_dir / "inputs.json").exists():
                raise ValueError("Qualification preflight failed; see preflight.log and summary.jsonl")
        else:
            return prepare_worker(args)
        if args.preflight_only:
            return 0
        failures = []
        data_identity = None
        metadata_identity = None
        for engine in _qualifiable_engines(args.output_dir, int(args.max_rss_gib * 1024**3)):
            events = args.output_dir / f"{engine}.jsonl"
            if events.exists():
                raise ValueError("Qualification output directory must be fresh")
            remaining = args.overall_seconds - elapsed_seconds(started)
            if remaining <= 0:
                raise TimeoutError("Qualification overall timeout")
            command = [
                sys.executable,
                "-m",
                "benchbox.core.tpcds.qualification.runner",
                "--worker",
                engine,
                "--output-dir",
                str(args.output_dir),
                "--private-dir",
                str(args.private_dir),
            ]
            result = supervise(
                command,
                events,
                args.output_dir / f"{engine}.log",
                args.query_seconds,
                remaining,
                int(args.max_rss_gib * 1024**3),
            )
            records = (
                [json.loads(line) for line in events.read_text(encoding="utf-8").splitlines()]
                if events.exists()
                else []
            )
            completed = [record["query"] for record in records if record["event"] == "query_result"]
            if completed != list(STATEMENTS):
                result = 1
            loaded = [record for record in records if record["event"] == "loaded"]
            if len(loaded) != 1:
                result = 1
            elif data_identity is None:
                data_identity = loaded[0]["table_data_sha256"]
                metadata_identity = loaded[0]["generator_metadata_sha256"]
            elif loaded[0]["table_data_sha256"] != data_identity:
                result = 1
                emit(events, {"event": "input_drift", "status": "error", "detail": "Data differs across engines"})
            if loaded and loaded[0]["generator_metadata_sha256"] != metadata_identity:
                emit(
                    events,
                    {
                        "event": "generation_metadata_difference",
                        "reference": metadata_identity,
                        "current": loaded[0]["generator_metadata_sha256"],
                    },
                )
            failures.append(bool(result))
            emit(
                args.output_dir / "summary.jsonl",
                {
                    "event": "engine_result",
                    "engine": engine,
                    "status": "failure" if result else "match",
                    "completed": len(completed),
                },
            )
        return int(any(failures))
    except Exception as exc:
        emit(args.output_dir / "summary.jsonl", {"event": "error", "status": "failure", "detail": str(exc)})
        return 1


def prepare_worker(args: argparse.Namespace) -> int:
    try:
        if args.answers_dir is None:
            from benchbox.core.expected_results.loader import _find_tpcds_answers_dir

            args.answers_dir = _find_tpcds_answers_dir()
        prepared = prepare(args.answers_dir)
        (args.output_dir / "inputs.json").write_text(json.dumps(prepared, indent=2), encoding="utf-8")
        emit(
            args.output_dir / "summary.jsonl",
            {
                "event": "preflight",
                "status": "complete",
                "queries": 99,
                "statements": 103,
                "raw_blocks_per_null_order": 104,
                "parameter_values_hash": prepared["parameter_values_hash"],
            },
        )
        return 0
    except Exception as exc:
        emit(args.output_dir / "summary.jsonl", {"event": "error", "status": "failure", "detail": str(exc)})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
