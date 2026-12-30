# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

import logging
import os
import shutil
from types import FrameType

os.environ.setdefault("POLARS_MAX_THREADS", "2")
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("NUMEXPR_NUM_THREADS", "1")
os.environ.setdefault("BENCHBOX_MAKE_TIMINGS", "0")
os.environ.setdefault("BENCHBOX_MIN_FREE_DISK_PERCENT", "0")
_GIT_LOCAL_ENV_FALLBACK = [
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_CONFIG",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
    "GIT_OBJECT_DIRECTORY",
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_IMPLICIT_WORK_TREE",
    "GIT_GRAFT_FILE",
    "GIT_INDEX_FILE",
    "GIT_NO_REPLACE_OBJECTS",
    "GIT_REPLACE_REF_BASE",
    "GIT_PREFIX",
    "GIT_SHALLOW_FILE",
    "GIT_COMMON_DIR",
]
try:
    import subprocess as _subprocess

    _git_local_env = _subprocess.run(
        ["git", "rev-parse", "--local-env-vars"], capture_output=True, text=True, check=True, timeout=10
    ).stdout.split()
except (OSError, _subprocess.SubprocessError):
    _git_local_env = []
for _git_local_key in {*_git_local_env, *_GIT_LOCAL_ENV_FALLBACK}:
    os.environ.pop(_git_local_key, None)
for _make_key in ("MAKEFLAGS", "MFLAGS", "MAKELEVEL", "MAKEOVERRIDES"):
    os.environ.pop(_make_key, None)

import sys
import time
import warnings
from functools import wraps
from pathlib import Path
from typing import Any

import pytest

pytest.register_assert_rewrite("tests.utilities.leak_detector")
import _benchbox_pytest_xdist_safety as _xdist_safety
import benchbox.utils as _benchbox_utils
from tests.utilities.optional_engines import (
    chdb_loaded,
    chdb_open_connection_error,
    chdb_open_count,
    install_chdb_open_counter,
)
from tests.utilities.owned_cli_state import owned_cli_state
from tests.utilities.session_isolation import active as isolated_session_active, host_lock, warn_lock_bypass

_benchbox_utils.host_lock = host_lock

pytest_plugins = [
    "tests.fixtures.database_fixtures",
    "tests.fixtures.test_data_fixtures",
    "tests.fixtures.result_dict_fixtures",
    "tests.fixtures.platform_fixtures",
    "tests.fixtures.utility_fixtures",
    "tests.utilities.leak_detector",
    "tests.utilities.module_state_guard",
    "tests.utilities.network_guard_plugin",
    "tests.utilities.process_state_guard",
]


_CONTAINER_CLIS = frozenset({"container", "docker", "mocker"})


@pytest.fixture(scope="session")
def refusing_container_clis(tmp_path_factory: pytest.TempPathFactory) -> Path:
    directory = tmp_path_factory.mktemp("refusing-container-clis")
    for name in _CONTAINER_CLIS:
        stub = directory / name
        stub.write_text('#!/bin/sh\necho "Tests cannot run container commands" >&2\nexit 127\n', encoding="utf-8")
        stub.chmod(0o755)
    return directory


@pytest.fixture(scope="session", autouse=True)
def refuse_real_container_commands(refusing_container_clis: Path):
    from tests.uat import docker_assets

    run = docker_assets.run_with_timeout

    def run_refusing_container_clis(argv, *args, **kwargs):
        name = Path(argv[0]).name
        if name in _CONTAINER_CLIS:
            argv = [str(refusing_container_clis / name), *argv[1:]]
        return run(argv, *args, **kwargs)

    with pytest.MonkeyPatch.context() as guard:
        guard.setenv("PATH", str(refusing_container_clis), prepend=os.pathsep)
        guard.setattr(docker_assets, "run_with_timeout", run_refusing_container_clis)
        yield


@pytest.fixture
def joinorder_canonical_tiny(tmp_path: Path) -> Path:
    source = Path(__file__).parent / "fixtures" / "joinorder_canonical_tiny"
    target = tmp_path / "joinorder_canonical_tiny"
    shutil.copytree(source, target)
    return target


_test_lock: Any = None
_test_databases_created = False


def _should_acquire_test_lock(config: pytest.Config) -> bool:
    if isolated_session_active():
        return False
    if hasattr(config, "workerinput"):
        return False
    if os.environ.get("BENCHBOX_SKIP_TEST_LOCK"):
        return False
    try:
        n = config.option.numprocesses
    except AttributeError:
        return False
    return bool(n)


def _is_xdist_remote_exec_namespace(globals_dict: dict[str, Any]) -> bool:
    return globals_dict.get("__name__") == "__channelexec__" and callable(globals_dict.get("worker_title"))


def _suppress_xdist_worker_title(start_frame: FrameType | None = None) -> bool:
    import inspect

    frame = start_frame or inspect.currentframe()
    if frame is None:
        return False
    if start_frame is None:
        frame = frame.f_back

    try:
        while frame is not None:
            if _is_xdist_remote_exec_namespace(frame.f_globals):
                frame.f_globals["worker_title"] = lambda title: None
                return True
            frame = frame.f_back
    finally:
        del frame

    return False


def _format_lock_refusal(test_lock_path, holder_info, exc, waited_note) -> str:
    return (
        f"\n\033[91m[benchbox] BLOCKED: A parallel test run is still active.\033[0m\n"
        f"  Lock file : {test_lock_path}\n"
        f"  Holder    : {holder_info}\n"
        f"  Detail    : {exc}\n"
        f"{waited_note}\n"
        f"  Options:\n"
        f"    \u2022 Wait for the other run to finish and retry; raise BENCHBOX_TEST_LOCK_WAIT_SECONDS to wait longer.\n"
        f"    \u2022 Check who holds the host lock:  make heavy-status\n"
        f"    \u2022 Run heavy work through the gate:  make heavy-run CMD='...'\n"
        f"    \u2022 Committed branch waiting on make pr-preflight? Run it and pr-open in a Claude cloud session:  make cloud-handoff\n"
        f"    \u2022 Rules for heavy work: docs/agent/heavy-work.md\n\n"
    )


def pytest_configure(config) -> None:
    global _test_lock

    if sys.platform == "darwin" and hasattr(config, "workerinput"):
        _suppress_xdist_worker_title()

    if not isolated_session_active() and not hasattr(config, "workerinput") and not _should_acquire_test_lock(config):
        warn_lock_bypass()

    if _should_acquire_test_lock(config):
        test_lock_path = host_lock.lock_path()
        wait_seconds = host_lock.wait_seconds_from_env()
        try:
            _test_lock = host_lock.acquire(
                test_lock_path,
                wait_seconds=wait_seconds,
                phase="pytest-session",
                gate="xdist",
                precheck=_xdist_safety._heavy_parallel_session(config),
            )
        except host_lock.AdmissionRefused as exc:
            pytest.exit(_xdist_safety._admission_refusal(exc), returncode=host_lock.EXIT_ADMISSION)
        except host_lock.LockUnavailable as exc:
            holder_info = host_lock.read_holder(test_lock_path)
            waited_note = (
                f"  Waited    : {wait_seconds:g}s (BENCHBOX_TEST_LOCK_WAIT_SECONDS)\n" if wait_seconds > 0 else ""
            )
            sys.stderr.write(_format_lock_refusal(test_lock_path, holder_info, exc, waited_note))
            sys.stderr.flush()
            os._exit(1)

    try:
        import duckdb as _duckdb_mod

        _original_duckdb_connect = _duckdb_mod.connect

        def _limited_duckdb_connect(*args, **kwargs):
            cfg = kwargs.get("config") or {}
            if isinstance(cfg, dict) and "threads" not in cfg:
                cfg["threads"] = "2"
                kwargs["config"] = cfg
            return _original_duckdb_connect(*args, **kwargs)

        _duckdb_mod.connect = _limited_duckdb_connect
    except ImportError:
        pass


def pytest_unconfigure(config) -> None:
    global _test_lock
    if _test_lock is not None:
        _test_lock.release()
        _test_lock = None


def _warn_on_unreasoned_skip_markers(items) -> None:
    if os.environ.get("BENCHBOX_SKIP_REASON_CHECK"):
        return
    offenders: list[str] = []
    for item in items:
        for marker in item.iter_markers():
            if marker.name not in {"skip", "skipif", "xfail"}:
                continue
            if marker.kwargs.get("reason"):
                continue
            if marker.name in {"skip", "xfail"} and marker.args and isinstance(marker.args[0], str):
                continue
            offenders.append(f"{item.nodeid}: @pytest.mark.{marker.name} without reason=")
    if offenders:
        import warnings

        for line in offenders[:20]:
            warnings.warn(line, UserWarning, stacklevel=0)
        if len(offenders) > 20:
            warnings.warn(
                f"... and {len(offenders) - 20} more skip/xfail markers without reason=",
                UserWarning,
                stacklevel=0,
            )


def _items_require_test_databases(items) -> bool:
    return any(item.get_closest_marker("integration") or item.get_closest_marker("database") for item in items)


def _create_test_databases() -> None:
    global _test_databases_created
    if _test_databases_created:
        return

    import subprocess
    import sys

    test_db_dir = Path(__file__).parent / "databases"
    test_db_dir.mkdir(exist_ok=True)

    create_script = test_db_dir / "create_test_databases.py"
    if create_script.exists():
        try:
            result = subprocess.run(
                [sys.executable, str(create_script)],
                capture_output=True,
                text=True,
                cwd=str(Path(__file__).parent.parent),
            )
            if result.returncode != 0:
                print(f"Warning: Failed to create test databases: {result.stderr}")
        except Exception as e:
            print(f"Warning: Error creating test databases: {e}")

    _test_databases_created = True


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(session, config, items) -> None:
    from tests.duration_policy import current_test_tier, validate_markers

    try:
        tier = current_test_tier()
    except ValueError as exc:
        raise pytest.UsageError(f"test tier is invalid: {exc}") from exc

    violations: list[str] = []
    for item in items:
        violations.extend(validate_markers(item))
        if tier in {"t1", "t2"} and item.get_closest_marker("quarantine") is not None:
            item.add_marker(pytest.mark.skip(reason=f"quarantined outside T3 ({tier})"))
    if violations:
        raise pytest.UsageError("test marker policy violations:\n" + "\n".join(violations))

    if _items_require_test_databases(items):
        _create_test_databases()


def pytest_report_header(config) -> str:
    import sqlite3

    return f"sqlite3.sqlite_version: {sqlite3.sqlite_version}"


def pytest_collection_finish(session) -> None:
    _warn_on_unreasoned_skip_markers(session.items)


@pytest.fixture(autouse=True)
def _owned_cli_invocations(_hermetic_state, monkeypatch: pytest.MonkeyPatch) -> None:
    from click.testing import CliRunner

    invoke = CliRunner.invoke

    @wraps(invoke)
    def invoke_owned(*args, **kwargs):
        with owned_cli_state():
            return invoke(*args, **kwargs)

    monkeypatch.setattr(CliRunner, "invoke", invoke_owned)


def _benchbox_loggers() -> dict[str, logging.Logger]:
    return {
        name: logger
        for name, logger in list(logging.root.manager.loggerDict.items())
        if isinstance(logger, logging.Logger)
        and (name == "benchbox" or name.startswith("benchbox.") or name == "mcp.server.transport_security")
    }


_LoggerState = tuple[int, list[logging.Handler], bool, bool, list[logging.Filter]]


def _snapshot_logger(logger: logging.Logger) -> _LoggerState:
    return logger.level, list(logger.handlers), logger.propagate, logger.disabled, list(logger.filters)


def _restore_logger(logger: logging.Logger, state: _LoggerState) -> None:
    logger.level = state[0]
    logger.handlers[:] = state[1]
    logger.propagate = state[2]
    logger.disabled = state[3]
    logger.filters[:] = state[4]


@pytest.fixture(autouse=True, scope="module")
def _chdb_connections_closed_after_module():
    counting = install_chdb_open_counter()
    opens_before = chdb_open_count()
    yield
    install_chdb_open_counter()
    if not chdb_loaded() or (counting and chdb_open_count() == opens_before):
        return
    reason = chdb_open_connection_error()
    if reason is not None:
        pytest.fail(
            "a test in this module left a chDB connection open, which breaks every later chDB client "
            f"in the same worker process: {reason}",
            pytrace=False,
        )


@pytest.fixture(autouse=True)
def _restore_logging_state():
    root_state = _snapshot_logger(logging.getLogger())
    known = {name: (logger, _snapshot_logger(logger)) for name, logger in _benchbox_loggers().items()}
    yield
    _restore_logger(logging.getLogger(), root_state)
    for name, logger in _benchbox_loggers().items():
        if name in known:
            _restore_logger(logger, known[name][1])
        else:
            _restore_logger(logger, (logging.NOTSET, [], True, False, []))
    logging.root.manager._clear_cache()


@pytest.fixture(autouse=True)
def _pinned_sqlite_engine_version():
    from tests.utilities.sqlite_engine_pin import pinned_sqlite_engine_version

    with pinned_sqlite_engine_version():
        yield


@pytest.fixture(autouse=True)
def _restore_arrow_memory_pool():
    try:
        import pyarrow as pa
    except ImportError:
        yield
        return
    original = pa.default_memory_pool()
    yield
    pa.set_memory_pool(original)


def pytest_sessionfinish(session, exitstatus) -> None:
    from pathlib import Path

    test_db_dir = Path(__file__).parent / "databases"

    if test_db_dir.exists():
        for db_file in test_db_dir.glob("*.duckdb"):
            try:
                db_file.unlink()
            except Exception as e:
                print(f"Warning: Could not remove {db_file}: {e}")


def pytest_terminal_summary(terminalreporter, config, exitstatus) -> None:
    if not config.pluginmanager.hasplugin("_cov"):
        return

    try:
        import io

        import coverage

        threshold = 80.0

        cov = coverage.Coverage(data_file=os.environ.get("COVERAGE_FILE", ".coverage"), config_file="pyproject.toml")
        cov.load()

        buf = io.StringIO()
        total = cov.report(ignore_errors=True, file=buf)

        if total < threshold:
            terminalreporter.write_sep(
                "-",
                f"WARNING: Test coverage {total:.2f}% is below threshold {threshold:.0f}%",
            )
    except Exception as e:
        terminalreporter.write_line(f"Note: Coverage warning check skipped: {e}")


def _tree_digest(root: Path) -> dict[str, tuple[int, str]]:
    import hashlib

    return {
        str(path.relative_to(root)): (path.stat().st_size, hashlib.sha256(path.read_bytes()).hexdigest())
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


@pytest.fixture(scope="session")
def tpch_sf001_data(tmp_path_factory: pytest.TempPathFactory):
    import shutil

    from benchbox.cli.config import ConfigManager
    from benchbox.core.benchmark_loader import get_benchmark_instance
    from benchbox.core.config import BenchmarkConfig
    from benchbox.core.system import SystemProfiler
    from benchbox.utils.output_path import normalize_output_root

    cache_root = tmp_path_factory.mktemp("shared_tpch_sf001")
    cached_dir = cache_root / "tpch_sf001"
    assert normalize_output_root(str(cache_root), "tpch", 0.01).replace("\\", "/") == str(cached_dir).replace("\\", "/")
    cli_config = ConfigManager()
    compress = cli_config.get("output.compression.enabled", False) and os.getenv(
        "BENCHBOX_NO_COMPRESSION", ""
    ).lower() not in ["true", "1", "yes", "on"]
    config = BenchmarkConfig(
        name="tpch",
        display_name="TPC-H",
        scale_factor=0.01,
        compress_data=compress,
        compression_type=cli_config.get("output.compression.type", "zstd"),
        compression_level=cli_config.get("output.compression.level", None),
    )
    benchmark = get_benchmark_instance(
        config,
        SystemProfiler().get_system_profile(),
        output_dir=cached_dir,
        quiet=True,
    )
    benchmark.generate_data()
    generated = _tree_digest(cached_dir)
    assert "_datagen_manifest.json" in generated

    def copy_to(destination: Path) -> str:
        shutil.copytree(cache_root, destination)
        return str(destination)

    yield copy_to
    assert _tree_digest(cached_dir) == generated


@pytest.fixture(scope="session")
def tpch_sf001_duckdb(tpch_sf001_data, tmp_path_factory: pytest.TempPathFactory):
    import duckdb

    from benchbox.core.tpch.queries import TPCHQueries
    from benchbox.core.tpch.schema import TABLES

    destination = tmp_path_factory.mktemp("tpch_sf001_duckdb") / "data"
    tpch_sf001_data(destination)
    tpch_dir = destination / "tpch_sf001"
    connection = duckdb.connect()
    for table in TABLES:
        files = sorted(path.as_posix() for path in tpch_dir.glob(f"{table.name}.tbl*"))
        assert files, f"BenchBox generator produced no data files for {table.name}"
        connection.execute(table.get_create_table_sql())
        names = [column.name for column in table.columns]
        spec = ", ".join(f"'{name}': 'VARCHAR'" for name in names)
        connection.execute(
            f"INSERT INTO {table.name} SELECT {', '.join(names)} "
            f"FROM read_csv({files!r}, delim='|', header=false, columns={{{spec}}})"
        )
    queries = TPCHQueries().get_all_queries()
    assert len(queries) == 22
    assert connection.execute("SELECT count(*) FROM lineitem").fetchone()[0] > 0
    yield connection, queries
    connection.close()
