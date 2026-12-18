from __future__ import annotations

import importlib.metadata
import os
import weakref
from collections.abc import Iterator
from contextlib import closing
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

from packaging.version import InvalidVersion, Version

from benchbox.core.execution_engine import (
    DEFAULT_EXECUTION_ENGINE,
    ExecutionEngineReceipt,
    platform_default_receipt,
    resolve_requested,
    supported_execution_engines,
)
from benchbox.core.results.fetch_mode import FETCH_MODE_ARROW
from benchbox.core.results.platform_options import sanitize_platform_options
from benchbox.core.results.timer_scope import TIMING_METHOD_QUERY_ONLY
from benchbox.utils.clock import elapsed_seconds, mono_time
from benchbox.utils.dialect_utils import split_sql_statements
from benchbox.utils.run_deadline import limit_to_remaining

from .base import DriverIsolationCapability, PlatformAdapter
from .base.config_utils import build_adapter_config, make_platform_config_builder
from .base.data_loading import (
    DataLoader,
    DataSource,
    FileFormatHandler,
    FileFormatRegistry,
    _open_binary_stream,
    escape_sql_string_literal,
    resolve_csv_dialect,
    validate_sql_identifier,
)
from .base.ddl_helpers import translate_schema_with_tpcds_fk_strip
from .base.sql_execution import execute_sql_query

if TYPE_CHECKING:
    import pyarrow as pa

HARDCHARGER_DEFAULT_PORT = 31337
HARDCHARGER_DRIVER_PACKAGE = "adbc-driver-hardcharger"
HARDCHARGER_MIN_VERSION = Version(version="2.15.0")
HARDCHARGER_SQL_DIALECT = "duckdb"
HARDCHARGER_ENGINE_NAME = "Hardcharger Engine"
HARDCHARGER_TIMING_BASIS = "client_observed_chargewire"
HARDCHARGER_DISTRIBUTION_SETTING = "hardcharger.distribution"
QUERY_TIMEOUT_OPTION = "hardcharger.query.timeout_seconds"
INGEST_BLOCK_BYTES = 8 * 1024 * 1024

_CREDENTIAL_FIELDS = ("username", "password", "auth_token")
_CONNECTION_FIELDS = (
    "host",
    "port",
    *_CREDENTIAL_FIELDS,
    "catalog",
    "schema",
    "tls",
    "tls_skip_verify",
    "tls_ca_cert",
    "allow_insecure_connection",
    "query_timeout",
    "session_settings",
    "allow_unverified_reuse",
)
_RUN_FIELDS = (
    "driver_package",
    "driver_version",
    "driver_version_requested",
    "driver_version_resolved",
    "driver_version_actual",
    "driver_runtime_strategy",
    "driver_runtime_path",
    "driver_runtime_python_executable",
    "driver_auto_install",
    "driver_auto_install_used",
    "dry_run",
    "verbose_enabled",
    "very_verbose",
)


def _quoted(name: str) -> str:
    escaped = name.replace('"', '""')
    return f'"{escaped}"'


def _enabled(value: Any) -> bool:
    return value.strip().lower() in {"1", "true", "yes", "on"} if isinstance(value, str) else bool(value)


def _session_statements(settings: Any) -> list[str]:
    entries = settings if isinstance(settings, dict) else {}
    if isinstance(settings, str):
        pairs = [entry.partition("=") for entry in settings.split(",") if entry.strip()]
        if not all(separator for _, separator, _ in pairs):
            raise ValueError("session_settings must be name=value pairs separated by commas")
        entries = {name: value for name, _, value in pairs}
    statements = []
    for name, value in entries.items():
        parts = [validate_sql_identifier(name=part, context="setting") for part in name.strip().split(".")]
        statements.append(f"SET SESSION {'.'.join(parts)} = '{escape_sql_string_literal(value=str(value).strip())}'")
    return statements


def _arrow_result(cursor: Any) -> pa.Table:
    import pyarrow as pa

    return pa.table({}) if cursor.description is None else cursor.fetch_arrow_table()


class HardchargerReadOnlyError(RuntimeError):
    pass


class HardchargerIngestHandler(FileFormatHandler):
    def __init__(self, data_source: DataSource) -> None:
        self.data_source = data_source

    def get_delimiter(self) -> str:
        return "|"

    def load_table(self, table_name: str, file_path: Path, connection: Any, benchmark: Any, logger: Any) -> int:
        return self.load_table_bulk(
            table_name=table_name, file_paths=[file_path], connection=connection, benchmark=benchmark, logger=logger
        )

    def load_table_bulk(
        self, table_name: str, file_paths: list[Path], connection: Any, benchmark: Any, logger: Any
    ) -> int:
        import pyarrow as pa
        import pyarrow.parquet as pq

        from benchbox.utils.file_format import is_parquet_format

        table = table_name.lower()
        with closing(thing=connection.cursor()) as cursor:
            if is_parquet_format(file_paths[0]):
                schema = pq.read_schema(where=file_paths[0])
                batches = (batch for path in file_paths for batch in pq.ParquetFile(source=path).iter_batches())
            else:
                cursor.execute(f"SELECT * FROM {_quoted(name=table)} LIMIT 0")
                target = cursor.fetch_arrow_table().schema
                schema = pa.schema([(field.name, field.type) for field in target])
                batches = (
                    batch
                    for path in file_paths
                    for batch in self._delimited_batches(
                        table=table_name, path=path, schema=schema, benchmark=benchmark
                    )
                )
            return cursor.adbc_ingest(
                table_name=table, data=pa.RecordBatchReader.from_batches(schema, batches), mode="append"
            )

    def _delimited_batches(self, table: str, path: Path, schema: pa.Schema, benchmark: Any) -> Iterator[pa.RecordBatch]:
        import pyarrow as pa
        import pyarrow.csv as pacsv

        from benchbox.utils.arrow_rows import open_csv_over_stream
        from benchbox.utils.file_format import get_column_names_with_trailing, has_trailing_delimiter, is_tpc_format

        dialect = resolve_csv_dialect(
            data_source=self.data_source, table_name=table, file_path=path, benchmark=benchmark
        )
        trailing = dialect.delimiter == "|" and has_trailing_delimiter(path, dialect.delimiter, schema.names)
        columns = get_column_names_with_trailing(schema.names, trailing)
        quote = dialect.quote or (False if is_tpc_format(path) else '"')
        with (
            _open_binary_stream(path, FileFormatRegistry.get_compression_handler(path)) as stream,
            open_csv_over_stream(
                stream,
                read_options=pacsv.ReadOptions(
                    column_names=columns, skip_rows=int(dialect.has_header), block_size=INGEST_BLOCK_BYTES
                ),
                parse_options=pacsv.ParseOptions(delimiter=dialect.delimiter, quote_char=quote),
                convert_options=pacsv.ConvertOptions(
                    column_types={**dict.fromkeys(columns, pa.string()), **dict(zip(schema.names, schema.types))},
                    include_columns=schema.names,
                    null_values=[] if dialect.null_marker is None else [dialect.null_marker],
                    strings_can_be_null=dialect.null_marker is not None,
                    true_values=["1", "t", "T", "true", "True", "TRUE"],
                    false_values=["0", "f", "F", "false", "False", "FALSE"],
                ),
            ) as reader,
        ):
            yield from reader


class HardchargerAdapter(PlatformAdapter):
    driver_isolation_capability = DriverIsolationCapability.FEASIBLE_CLIENT_ONLY
    plan_capture_phase_eligible = True
    timing_method = TIMING_METHOD_QUERY_ONLY
    physical_identifier_case = "lower"
    default_fetch_mode = FETCH_MODE_ARROW
    _supported_tuning_type_names = ()

    def __init__(self, **config: Any) -> None:
        super().__init__(**config)
        self.host = config.get("host") or "localhost"
        self.port = int(HARDCHARGER_DEFAULT_PORT if config.get("port") is None else config["port"])
        self.username = config.get("username")
        self.password = config.get("password")
        self.auth_token = config.get("auth_token")
        self.catalog = config.get("catalog")
        self.schema = config.get("schema")
        self.tls = _enabled(value=config.get("tls", True))
        self.tls_skip_verify = _enabled(value=config.get("tls_skip_verify"))
        self.tls_ca_cert = config.get("tls_ca_cert")
        self.allow_insecure_connection = _enabled(value=config.get("allow_insecure_connection"))
        self.query_timeout = float(config.get("query_timeout") or 0)
        self.session_statements = _session_statements(settings=config.get("session_settings"))
        self._engine_receipt = self.resolve_execution_engine(config.get("execution_engine") or DEFAULT_EXECUTION_ENGINE)
        self.engine_statements = _session_statements(settings=self._engine_receipt.applied_native)
        if self.engine_statements and any(
            statement.lower().startswith(f"set session {HARDCHARGER_DISTRIBUTION_SETTING} =")
            for statement in self.session_statements
        ):
            raise ValueError(
                f"session_settings cannot set {HARDCHARGER_DISTRIBUTION_SETTING} when an execution engine is selected"
            )
        self.allow_unverified_reuse = _enabled(value=config.get("allow_unverified_reuse"))
        self.skip_database_management = True
        self.server_info: dict[str, Any] = {}
        self._existing_db_decided = False
        self._engine_sessions: weakref.WeakSet[Any] = weakref.WeakSet()
        self._validate_configuration()
        self._driver = None if self.dry_run else self._load_driver()

    @staticmethod
    def _load_driver() -> Any:
        try:
            from adbc_driver_hardcharger import dbapi
        except ImportError as exc:
            raise ImportError("Install the Hardcharger ADBC driver with uv add 'benchbox[hardcharger]'") from exc
        return dbapi

    def _validate_configuration(self) -> None:
        if any(char in self.host for char in "/?#@\\%") or any(char.isspace() for char in self.host):
            raise ValueError("Provide a Hardcharger hostname or IP address without URI options or credentials")
        if not 1 <= self.port <= 65535:
            raise ValueError("Hardcharger port must be between 1 and 65535")
        if self.password and self.auth_token:
            raise ValueError("Set either password or auth_token for Hardcharger, not both")
        if (not self.tls or self.tls_skip_verify) and not self.allow_insecure_connection:
            raise ValueError(
                "Hardcharger connections use verified TLS. For local development only, combine tls=false or "
                "tls_skip_verify=true with allow_insecure_connection=true"
            )
        if self.query_timeout < 0:
            raise ValueError("query_timeout must be 0 (no limit) or a positive number of seconds")

    @property
    def platform_name(self) -> str:
        return "Hardcharger"

    def get_target_dialect(self) -> str:
        return HARDCHARGER_SQL_DIALECT

    def resolve_execution_engine(self, requested: str) -> ExecutionEngineReceipt:
        resolved = resolve_requested(platform="hardcharger", value=requested)
        if resolved == DEFAULT_EXECUTION_ENGINE:
            return platform_default_receipt(platform="hardcharger", requested=requested)
        return ExecutionEngineReceipt(
            requested=resolved,
            applied=resolved,
            applied_class=supported_execution_engines(platform="hardcharger")[resolved].engine_class,
            applied_native={HARDCHARGER_DISTRIBUTION_SETTING: resolved},
            resolution="explicit",
        )

    @staticmethod
    def add_cli_arguments(parser: Any) -> None:
        if not hasattr(parser, "add_argument_group"):
            return
        group = parser.add_argument_group(title="Hardcharger Arguments")
        group.add_argument("--hardcharger-host", dest="host", help="Hardcharger server or cluster endpoint")
        group.add_argument("--hardcharger-port", dest="port", type=int, help="Chargewire port (default 31337)")
        group.add_argument("--hardcharger-username", dest="username", help="Hardcharger username")
        group.add_argument("--hardcharger-catalog", dest="catalog", help="Catalog attached on the server")
        group.add_argument("--hardcharger-schema", dest="schema", help="Schema for the benchmark tables")

    @classmethod
    def from_config(cls, config: dict[str, Any]) -> HardchargerAdapter:
        settings = build_adapter_config(
            config=config, platform="hardcharger", generated_key=None, fields=_CONNECTION_FIELDS, include_none=False
        )
        for field in _CREDENTIAL_FIELDS:
            if not settings.get(field):
                settings[field] = os.environ.get(f"HARDCHARGER_{field.upper()}")
        if not settings.get("schema") and config.get("benchmark") and config.get("scale_factor") is not None:
            from benchbox.utils.database_naming import generate_database_name

            name = generate_database_name(
                benchmark_name=config["benchmark"],
                scale_factor=config["scale_factor"],
                platform="hardcharger",
                tuning_config=config.get("tuning_config"),
            )
            settings["schema"] = f"benchbox_{name}".lower().replace("-", "_")
        settings["execution_engine"] = config.get("execution_engine") or DEFAULT_EXECUTION_ENGINE
        settings["force_recreate"] = config.get("force", config.get("force_recreate", False))
        return cls(**settings, **{key: config[key] for key in _RUN_FIELDS if key in config})

    @property
    def uri(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"hardcharger://{host}:{self.port}" + ("" if self.tls else "?tls=false")

    def _redact(self, text: str) -> str:
        for secret in filter(None, (self.password, self.auth_token)):
            text = text.replace(str(secret), "****")
        return str(sanitize_platform_options({"message": text})["message"])

    def _connect(self, schema: str | None) -> Any:
        driver = self._driver or self._load_driver()
        connection = None
        try:
            connection = driver.connect(
                uri=self.uri,
                username=self.username,
                password=self.password,
                access_token=self.auth_token,
                tls_skip_verify=self.tls_skip_verify,
                tls_root_certs=self.tls_ca_cert,
                catalog=self.catalog,
                db_schema=schema,
            )
            for statement in self.session_statements:
                self._rows(connection=connection, sql=statement)
        except Exception as exc:
            if connection is not None:
                connection.close()
            raise RuntimeError(
                f"Could not open a Hardcharger session at {self.host}:{self.port}: {self._redact(text=str(exc))}"
            ) from None
        return connection

    @staticmethod
    def _rows(connection: Any, sql: str, parameters: Any = None) -> list[Any]:
        with closing(thing=connection.cursor()) as cursor:
            cursor.execute(sql, parameters)
            return [] if cursor.description is None else cursor.fetchall()

    def _server_identity(self, connection: Any) -> dict[str, Any]:
        try:
            ((server, engine),) = self._rows(connection=connection, sql="SELECT HARDCHARGER_VERSION(), version()")
            version = Version(version=str(server))
        except InvalidVersion:
            raise ValueError("Hardcharger returned an invalid version") from None
        except Exception as exc:
            raise RuntimeError(f"Unable to identify the Hardcharger server ({self._redact(text=str(exc))})") from None
        if version < HARDCHARGER_MIN_VERSION:
            raise ValueError(f"BenchBox requires Hardcharger {HARDCHARGER_MIN_VERSION} or newer, found {version}")
        settings = dict(
            self._rows(
                connection=connection,
                sql="SELECT name, value FROM hardcharger_settings() "
                "WHERE name IN ('hardcharger.cluster_enabled', 'hardcharger.distribution', 'hardcharger.read_only') "
                "UNION ALL SELECT name, value FROM duckdb_settings() WHERE name IN ('memory_limit', 'threads')",
            )
        )
        cluster = settings.get("hardcharger.cluster_enabled")
        return {
            "hardcharger_version": str(version),
            "engine_name": HARDCHARGER_ENGINE_NAME,
            "duckdb_base_version": str(engine).lstrip("v"),
            "cluster_enabled": None if cluster is None else str(cluster).lower() == "true",
            "distribution": settings.get("hardcharger.distribution"),
            "read_only": _enabled(value=settings.get("hardcharger.read_only")),
            "memory_limit": settings.get("memory_limit"),
            "threads": settings.get("threads"),
        }

    def create_connection(self, **connection_config: Any) -> Any:
        self.log_operation_start(operation="Hardcharger connection")
        with closing(thing=self._connect(schema=None)) as connection:
            self.server_info = self._server_identity(connection=connection)
            if self.force_recreate and self.server_info.get("read_only"):
                raise HardchargerReadOnlyError(
                    "force_recreate needs a writable Hardcharger server; this one is read-only"
                )
            if self.schema and not self._rows(
                connection=connection,
                sql="SELECT 1 FROM information_schema.schemata "
                "WHERE catalog_name = current_database() AND schema_name = ?",
                parameters=(self.schema,),
            ):
                self._rows(connection=connection, sql=f"CREATE SCHEMA IF NOT EXISTS {_quoted(name=self.schema)}")
        if not self._existing_db_decided:
            self._existing_db_decided = True
            self.handle_existing_database(**connection_config)
            if self.force_recreate:
                self._drop_benchmark_tables()
        connection = self._connect(schema=self.schema)
        self.log_operation_complete(
            operation="Hardcharger connection", details=f"Hardcharger {self.server_info['hardcharger_version']}"
        )
        return connection

    def _drop_benchmark_tables(self) -> None:
        with closing(thing=self._connect(schema=self.schema)) as connection:
            for table in reversed(self._get_expected_tables(getattr(self, "benchmark", None)) or []):
                self._rows(connection=connection, sql=f"DROP TABLE IF EXISTS {_quoted(name=table.lower())}")

    def new_stream_connection(self, connection: Any, *, benchmark_type: str | None = None) -> Any:
        del connection, benchmark_type
        return self._connect(schema=self.schema)

    def _loaded_rows(self, connection: Any, tables: list[str]) -> dict[str, int]:
        present = self._rows(
            connection=connection,
            sql="SELECT lower(table_name) FROM information_schema.tables "
            "WHERE table_catalog = current_database() AND table_schema = current_schema()",
        )
        counts = {}
        for table in {name.lower() for name in tables} & {name for (name,) in present}:
            ((counts[table],),) = self._rows(connection=connection, sql=f"SELECT count(*) FROM {_quoted(name=table)}")
        return counts

    def _generated_rows(self) -> dict[str, int]:
        from benchbox.core.manifest import ManifestV2, load_manifest
        from benchbox.core.manifest.io import upgrade_v1_to_v2
        from benchbox.utils.datagen_manifest import MANIFEST_FILENAME

        try:
            manifest = load_manifest(Path(self.benchmark.output_dir) / MANIFEST_FILENAME)
        except (OSError, TypeError, ValueError, KeyError) as exc:
            self.logger.debug("Generated row counts are unavailable: %s", type(exc).__name__)
            return {}
        tables = (manifest if isinstance(manifest, ManifestV2) else upgrade_v1_to_v2(manifest)).tables
        return {
            name.lower(): sum(entry.row_count for entry in next(iter(table.formats.values()), []))
            for name, table in tables.items()
        }

    def check_benchmark_tables_exist(self, **connection_config: Any) -> bool:
        del connection_config
        expected = self._get_expected_tables(getattr(self, "benchmark", None)) or []
        if self.force_recreate or not expected:
            return False
        with closing(thing=self._connect(schema=self.schema)) as connection:
            loaded = self._loaded_rows(connection=connection, tables=expected)
        if len(loaded) < len(expected) or not all(loaded.values()):
            return False
        generated = self._generated_rows()
        if any(generated.get(table, rows) != rows for table, rows in loaded.items()):
            return False
        return self.allow_unverified_reuse or all(generated.get(table) for table in loaded)

    def create_schema(self, benchmark: Any, connection: Any) -> float:
        start = mono_time()
        self._log_constraint_configuration(*self._get_constraint_configuration())
        tables = self._get_expected_tables(benchmark) or []
        held = self._loaded_rows(connection=connection, tables=tables)
        if held:
            raise RuntimeError(
                f"Hardcharger schema {self.schema or 'main'} already has benchmark tables "
                f"({', '.join(f'{name}: {rows} rows' for name, rows in sorted(held.items()))}). Use "
                "--force to rebuild them or choose another schema. allow_unverified_reuse=true queries preloaded tables "
                "when there is no generated data to compare them with"
            )
        schema_sql = translate_schema_with_tpcds_fk_strip(self, benchmark, HARDCHARGER_SQL_DIALECT)
        for statement in split_sql_statements(schema_sql, HARDCHARGER_SQL_DIALECT):
            self._rows(connection=connection, sql=statement)
        return elapsed_seconds(start)

    def load_data(
        self, benchmark: Any, connection: Any, data_dir: Path
    ) -> tuple[dict[str, int], float, dict[str, Any] | None]:
        def ingest_handler(
            file_path: Path, adapter: Any, benchmark: Any, table_name: str, data_source: DataSource
        ) -> HardchargerIngestHandler:
            return HardchargerIngestHandler(data_source=data_source)

        loader = DataLoader(
            adapter=self,
            benchmark=benchmark,
            connection=connection,
            data_dir=data_dir,
            handler_factory=ingest_handler,
        )
        return *loader.load(), None

    def gather_statistics(self, connection: Any, table_names: list[str]) -> tuple[str, int]:
        for table in table_names:
            self._rows(connection=connection, sql=f"ANALYZE {_quoted(name=table.lower())}")
        return "explicit", len(table_names)

    def configure_for_benchmark(self, connection: Any, benchmark_type: str) -> None:
        self.log_very_verbose(message=f"Hardcharger session ready for {benchmark_type}")

    def apply_platform_optimizations(self, platform_config: Any, connection: Any) -> None:
        self.log_very_verbose(message="Hardcharger manages its own optimizations")

    def apply_constraint_configuration(self, primary_key_config: Any, foreign_key_config: Any, connection: Any) -> None:
        self.log_very_verbose(message="Hardcharger constraints come from the generated CREATE TABLE statements")

    def execute_query(
        self,
        connection: Any,
        query: str,
        query_id: str,
        benchmark_type: str | None = None,
        scale_factor: float | None = None,
        validate_row_count: bool = True,
        stream_id: int | None = None,
    ) -> dict[str, Any]:
        timeout = limit_to_remaining(self.query_timeout or None)
        limit = "0" if timeout is None else f"{max(timeout, 0.001):.3f}"
        connection.adbc_connection.set_options(**{QUERY_TIMEOUT_OPTION: limit})
        if self.engine_statements and connection not in self._engine_sessions:
            for statement in self.engine_statements:
                self._rows(connection=connection, sql=statement)
            self._engine_sessions.add(connection)
        return self.execute_query_with_plan_capture(
            self._execute_sql,
            connection=connection,
            query=query,
            query_id=query_id,
            benchmark_type=benchmark_type,
            scale_factor=scale_factor,
            validate_row_count=validate_row_count,
            stream_id=stream_id,
        )

    def _execute_sql(self, connection: Any, query: str, query_id: str, **options: Any) -> dict[str, Any]:
        result = execute_sql_query(
            connection,
            query,
            query_id,
            log_verbose=self.log_verbose,
            build_query_result_with_validation=self._build_query_result_with_validation,
            timing_fields_for=self.timing_fields_for,
            fetch_mode=self.fetch_mode,
            fetch_arrow=_arrow_result,
            **options,
        )
        if result.get("error"):
            result["error"] = self._redact(text=str(result["error"]))
        return result

    def get_query_plan(self, connection: Any, query: str) -> str | None:
        from benchbox.core.query_plans.parsers.duckdb import extract_explain_json
        from benchbox.platforms.base.result_capture import is_dml_query

        options = "ANALYZE, FORMAT JSON" if self.analyze_plans and not is_dml_query(query) else "FORMAT JSON"
        try:
            rows = self._rows(connection=connection, sql=f"EXPLAIN ({options}) {query}")
        except Exception as exc:
            self.logger.warning("Could not get the Hardcharger query plan: %s", self._redact(text=str(exc)))
            return None
        return extract_explain_json(rows)

    def get_query_plan_parser(self) -> Any:
        from benchbox.core.query_plans.parsers.duckdb import DuckDBQueryPlanParser

        return DuckDBQueryPlanParser()

    def get_platform_info(self, connection: Any = None) -> dict[str, Any]:
        if not self.server_info and connection is not None:
            self.server_info = self._server_identity(connection=connection)
        configuration = {field: getattr(self, field) for field in _CONNECTION_FIELDS if field != "session_settings"}
        configuration["session_settings"] = self.session_statements or None
        return {
            **super().get_platform_info(connection),
            "platform_type": "hardcharger",
            "platform_version": self.server_info.get("hardcharger_version", "unknown"),
            "connection_mode": "server",
            "host": self.host,
            "port": self.port,
            "configuration": sanitize_platform_options(
                {key: value for key, value in configuration.items() if value is not None}, redact_usernames=True
            ),
            "client_library_version": self._client_version(),
            "timing_basis": HARDCHARGER_TIMING_BASIS,
            "engine_name": self.server_info.get("engine_name", HARDCHARGER_ENGINE_NAME),
            "duckdb_base_version": self.server_info.get("duckdb_base_version"),
            "cluster_enabled": self.server_info.get("cluster_enabled"),
            "distribution": self.server_info.get("distribution"),
            "read_only": self.server_info.get("read_only"),
            "execution_engine": asdict(self._engine_receipt),
        }

    @staticmethod
    def _client_version() -> str | None:
        try:
            return importlib.metadata.version(distribution_name=HARDCHARGER_DRIVER_PACKAGE)
        except importlib.metadata.PackageNotFoundError:
            return None

    def _get_platform_metadata(self, connection: Any) -> dict[str, Any]:
        return {
            **super()._get_platform_metadata(connection),
            **self.server_info,
            "session_settings": list(self.session_statements),
            "timing_basis": HARDCHARGER_TIMING_BASIS,
        }


_build_hardcharger_config = make_platform_config_builder(
    platform_type="hardcharger",
    module_name=__name__,
    default_display_name="Hardcharger",
    default_driver_package=HARDCHARGER_DRIVER_PACKAGE,
    platform_fields=_CONNECTION_FIELDS,
    field_defaults={"host": "localhost", "port": HARDCHARGER_DEFAULT_PORT},
    consume_explicit_options=True,
)
