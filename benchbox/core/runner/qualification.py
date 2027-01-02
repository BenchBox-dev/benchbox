from __future__ import annotations

import dataclasses
import os
import shutil
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any, NamedTuple

from benchbox.core.qualification.execution import (
    Executor,
    Prepare,
    cursor_executor,
    lookup_executor,
    submit_unchanged,
)
from benchbox.core.qualification.receipt import bind_receipt
from benchbox.core.results.builder import normalize_benchmark_id
from benchbox.core.results.execution_variant import strip_dataframe_display_suffix
from benchbox.core.results.query_status import (
    QUALIFICATION_SCALE_FACTOR,
    is_qualification_database_name,
)
from benchbox.utils.database_naming import QUALIFICATION_DATABASE_SUFFIX
from benchbox.utils.scale_factor import format_scale_factor

DATABASE_IDENTITY_KEYS = ("database_path", "database", "schema", "dataset", "database_name")
DATAFRAME_DIALECT = "ansi"
QUALIFIED_BENCHMARKS = ("tpch", "tpcds")


def qualification_benchmark_id(benchmark_name: str) -> str:
    benchmark_id = normalize_benchmark_id(benchmark_name)
    if benchmark_id not in QUALIFIED_BENCHMARKS:
        raise ValueError(f"The qualify phase is defined for TPC-H and TPC-DS only, not {benchmark_name!r}")
    return benchmark_id


def _suffixed(identity: str) -> str:
    root, extension = os.path.splitext(identity)
    return f"{root}{QUALIFICATION_DATABASE_SUFFIX}{extension}"


def qualification_platform_config(platform_config: Mapping[str, Any] | None, benchmark_id: str) -> dict[str, Any]:
    config = dict(platform_config or {})
    config["benchmark"] = f"{benchmark_id}{QUALIFICATION_DATABASE_SUFFIX}"
    config["scale_factor"] = QUALIFICATION_SCALE_FACTOR
    config["force"] = True
    config["force_recreate"] = False
    for key in DATABASE_IDENTITY_KEYS:
        if config.get(key):
            config[key] = _suffixed(str(config[key]))
    return config


def qualification_benchmark_config(benchmark_config: Any) -> Any:
    return benchmark_config.model_copy(
        update={"scale_factor": QUALIFICATION_SCALE_FACTOR, "queries": None, "test_execution_type": "standard"}
    )


def database_identity(adapter: Any) -> str | None:
    for key in DATABASE_IDENTITY_KEYS:
        value = getattr(adapter, key, None)
        if isinstance(value, (str, os.PathLike)) and str(value) and str(value) != ":memory:":
            return str(value)
    return None


def database_name(identity: str) -> str:
    return Path(identity).stem


def _database_record(identity: str | None, benchmark_id: str) -> dict[str, Any]:
    name = database_name(identity) if identity else f"{benchmark_id}{QUALIFICATION_DATABASE_SUFFIX}"
    return {"name": name, "scale_factor": QUALIFICATION_SCALE_FACTOR}


def qualification_data_directory(benchmark: Any, benchmark_name: str) -> Path:
    return Path(benchmark.output_dir).parent / f"{benchmark_name}_{format_scale_factor(QUALIFICATION_SCALE_FACTOR)}"


def run_generator(benchmark: Any) -> tuple[str, str | None]:
    from benchbox.utils.datagen_backend import NATIVE_BACKEND_NAME, manifest_backend_name, resolve_bound_backend

    bound = resolve_bound_backend(benchmark)
    backend = "native" if manifest_backend_name(bound.name) == NATIVE_BACKEND_NAME else "legacy"
    return backend, bound.version


class RunGenerator(NamedTuple):
    backend: str
    version: str | None
    data: dict[str, str | None]


def require_run_generator_data(benchmark: Any, data_directory: Path, benchmark_id: str) -> RunGenerator:
    from benchbox.utils.datagen_backend import manifest_backend_name
    from benchbox.utils.datagen_manifest import MANIFEST_FILENAME, load_manifest
    from benchbox.utils.datagen_version import manifest_backend_is_current

    backend, version = run_generator(benchmark)
    try:
        manifest = load_manifest(Path(data_directory) / MANIFEST_FILENAME)
    except (OSError, ValueError):
        manifest = {}
    written_backend = manifest_backend_name(manifest.get("generator_backend") or "legacy")
    written_version = manifest.get("generator_backend_version")
    if not manifest_backend_is_current(manifest, benchmark_id, expected_backend=backend):
        raise RuntimeError(
            f"The qualification data in {data_directory} was written by {written_backend} "
            f"{written_version or ''}, not the run's {backend} generator"
        )
    data = {"backend": written_backend, "version": str(written_version) if written_version is not None else None}
    return RunGenerator(backend, version, data)


def _qualify(
    benchmark_id: str,
    execute: Executor,
    dialect: str,
    database: dict[str, Any],
    identity: dict[str, Any],
    generator: RunGenerator,
    prepare: Prepare | None,
) -> dict[str, Any]:
    if benchmark_id == "tpch":
        from benchbox.core.tpch.qualification import qualify_tpch

        receipt = qualify_tpch(
            execute,
            dialect,
            database,
            identity,
            backend=generator.backend,
            backend_version=generator.version,
            prepare=prepare,
        )
    else:
        from benchbox.core.expected_results.loader import _find_tpcds_answers_dir
        from benchbox.core.tpcds.qualification.library import qualify_tpcds

        receipt = qualify_tpcds(
            execute,
            _find_tpcds_answers_dir(),
            dialect,
            database,
            identity,
            backend=generator.backend,
            prepare=prepare,
        )
    return dataclasses.replace(receipt, generator={**receipt.generator, "data": generator.data}).to_dict()


def _path_present(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _reason_to_keep(adapter: Any, connection_config: Mapping[str, Any], *, loaded: bool) -> str | None:
    if not loaded:
        try:
            marked = adapter.may_delete_database(**connection_config)
        except Exception as exc:
            return f"its BenchBox marker could not be read ({exc})"
        if not marked:
            return "it has no BenchBox marker, so BenchBox cannot tell that it made this database"
    try:
        foreign = adapter.find_unrelated_objects(**connection_config)
    except Exception as exc:
        return f"its objects could not be listed, so it may hold data that BenchBox did not create ({exc})"
    if not foreign:
        return None
    shown = ", ".join(foreign[:10]) + (f" and {len(foreign) - 10} more" if len(foreign) > 10 else "")
    return f"it holds objects that do not belong to this benchmark ({shown})"


def _drop_server_database(
    adapter: Any, name: str, connection_config: Mapping[str, Any], *, loaded: bool, failure: BaseException | None
) -> None:
    reason = _reason_to_keep(adapter, connection_config, loaded=loaded)
    if reason is None:
        adapter.drop_database(**connection_config)
        return
    hint = getattr(adapter, "manual_drop_hint", None)
    remedy = hint or "Check what it holds and remove it with the platform's own tools"
    message = f"The qualification database {name!r} was not dropped: {reason}. {remedy}, then qualify again."
    if failure is None:
        raise RuntimeError(message)
    if isinstance(failure, Exception):
        raise RuntimeError(f"{failure} {message}") from failure
    failure.add_note(message)


def qualify_sql(
    *,
    benchmark_id: str,
    adapter: Any,
    benchmark: Any,
    main_identity: str | None,
    connection_config: Mapping[str, Any],
) -> dict[str, Any]:
    identity = database_identity(adapter)
    database = _database_record(identity, benchmark_id)
    if main_identity is not None and (identity == main_identity or database_name(main_identity) == database["name"]):
        raise RuntimeError("The qualification database must differ from the run's own database")
    if not is_qualification_database_name(database["name"]):
        raise RuntimeError(
            f"The qualification database {database['name']!r} must be named with the token "
            f"'<name>{QUALIFICATION_DATABASE_SUFFIX}'"
        )
    local_path = adapter.get_database_path(**connection_config)
    if identity is None and local_path != ":memory:":
        raise RuntimeError("Cannot identify the isolated qualification database")
    path = Path(local_path) if local_path and local_path != ":memory:" else None
    wal = path.with_name(f"{path.name}.wal") if path is not None else None
    if path is not None and (
        not is_qualification_database_name(path.stem)
        or path.is_symlink()
        or (main_identity is not None and path.resolve() == Path(main_identity).resolve())
    ):
        raise RuntimeError("The local qualification database path is not isolated")
    if wal is not None and (wal.exists() or wal.is_symlink()):
        raise RuntimeError("The local qualification database write-ahead log already exists")
    if (path is not None and _path_present(path)) or adapter.check_database_exists(**connection_config):
        raise RuntimeError(f"Qualification database {database['name']!r} already exists")
    generator = require_run_generator_data(benchmark, Path(benchmark.output_dir), benchmark_id)
    connection = None
    failure = None
    try:
        connection = adapter.open_loaded_database(benchmark, **connection_config)
        if benchmark_id == "tpcds":
            from benchbox.core.tpcds.queries import tpcds_query_target

            target = tpcds_query_target(adapter)
        else:
            target = adapter.get_target_dialect()
        return _qualify(
            benchmark_id,
            cursor_executor(connection),
            target,
            database,
            {"execution": "sql"},
            generator,
            getattr(adapter, "prepare_sql_for_execution", submit_unchanged),
        )
    except BaseException as exc:
        failure = exc
        raise
    finally:
        try:
            if connection is not None:
                adapter.close_connection(connection)
        finally:
            if path is not None:
                if path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path)
                else:
                    path.unlink(missing_ok=True)
                if wal is not None:
                    wal.unlink(missing_ok=True)
            elif identity is not None and adapter.check_database_exists(**connection_config):
                _drop_server_database(
                    adapter, database["name"], connection_config, loaded=connection is not None, failure=failure
                )


def dataframe_runners(
    benchmark_id: str, context: Any, family: str, generator: tuple[str, str | None] | None = None
) -> dict[str, Callable[[], Any]]:
    from benchbox.core.equivalence.dataframe_surface import materialize_rows

    if benchmark_id != "tpch":
        raise ValueError("The qualify phase on a DataFrame platform is defined for TPC-H only")
    import importlib

    from benchbox.core.tpch.benchmark import TPCHBenchmark
    from benchbox.core.tpch.qualification import STATEMENTS

    importlib.import_module("benchbox.core.dataframe.benchmark_suite")
    from benchbox.core.tpch.dataframe_queries import TPCH_DATAFRAME_QUERIES, set_scale_factor_for_benchmark

    set_scale_factor_for_benchmark("tpch", QUALIFICATION_SCALE_FACTOR)
    sql_source = TPCHBenchmark(scale_factor=QUALIFICATION_SCALE_FACTOR)
    if generator is not None:
        from benchbox.utils.native_datagen import bind_datagen_backend

        bind_datagen_backend(sql_source, *generator)
    runners: dict[str, Callable[[], Any]] = {}
    for statement in STATEMENTS:
        definition = TPCH_DATAFRAME_QUERIES.get_or_raise(f"Q{statement}")
        sql = sql_source.get_query(int(statement), scale_factor=QUALIFICATION_SCALE_FACTOR, dialect=DATAFRAME_DIALECT)
        runners[sql] = lambda definition=definition: materialize_rows(definition.get_impl_for_family(family)(context))
    return runners


def qualify_dataframe(*, benchmark_id: str, adapter: Any, benchmark: Any, data_directory: Path) -> dict[str, Any]:
    generator = require_run_generator_data(benchmark, data_directory, benchmark_id)
    context = adapter.load_benchmark_into_context(benchmark, data_directory, scale_factor=QUALIFICATION_SCALE_FACTOR)
    try:
        runners = dataframe_runners(benchmark_id, context, adapter.family, (generator.backend, generator.version))
        return _qualify(
            benchmark_id,
            lookup_executor(runners),
            DATAFRAME_DIALECT,
            _database_record(None, benchmark_id),
            {"execution": "dataframe", "family": adapter.family},
            generator,
            None,
        )
    finally:
        context.clear_tables()


def attach_qualification(result: Any, receipt: dict[str, Any], load_started_at: datetime) -> Any:
    bound = bind_receipt(
        receipt,
        run_id=result.execution_id,
        run_timestamp=result.timestamp,
        load_started_at=load_started_at,
        platform=strip_dataframe_display_suffix(result.platform),
    )
    result.validation_details = {**(result.validation_details or {}), "qualification": bound}
    return result


def assign_execution_id(result: Any, execution_id: str) -> None:
    result.execution_id = execution_id
    receipt = (result.validation_details or {}).get("qualification")
    if isinstance(receipt, Mapping) and isinstance(receipt.get("run"), Mapping):
        rebound = {**receipt, "run": {**receipt["run"], "id": execution_id}}
        result.validation_details = {**result.validation_details, "qualification": rebound}
