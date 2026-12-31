from __future__ import annotations

import hashlib
import importlib.metadata
import os
import weakref
from collections.abc import Mapping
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
from benchbox.platforms.base.external_objects import DUCKDB_VIEWS_SQL, TABLE, VIEW
from benchbox.utils.clock import elapsed_seconds, mono_time
from benchbox.utils.dialect_utils import split_sql_statements
from benchbox.utils.iceberg_layout import is_iceberg_directory, open_iceberg_directory
from benchbox.utils.run_deadline import limit_to_remaining

from .base import DriverIsolationCapability, PlatformAdapter
from .base.config_utils import build_adapter_config, make_platform_config_builder
from .base.connection_lifecycle import duckdb_names_written_elsewhere
from .base.data_loading import (
    DataLoader,
    DataSource,
    FileFormatHandler,
    escape_sql_string_literal,
    is_delta_table_dir,
    open_delta_table,
    resolve_csv_dialect,
    validate_sql_identifier,
)
from .base.ddl_helpers import translate_schema_with_tpcds_fk_strip
from .base.external_scan import (
    ExternalScan,
    detect_external_scan,
    get_benchmark_column_names,
    is_ducklake_dir,
    resolve_external_data_source,
)
from .base.local_sources import FILE_FORMATS, TABLE_FOLDER_FORMATS, exact_local_sources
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


def _parse_session_settings(settings: Any) -> dict[str, str]:
    entries = settings if isinstance(settings, Mapping) else {}
    if isinstance(settings, str):
        pairs = [entry.partition("=") for entry in settings.split(",") if entry.strip()]
        if not all(separator for _, separator, _ in pairs):
            raise ValueError("session_settings must be name=value pairs separated by commas")
        entries = {name: value for name, _, value in pairs}
    parsed = {}
    for name, value in entries.items():
        parts = [validate_sql_identifier(name=part, context="setting") for part in name.strip().split(".")]
        parsed[".".join(parts)] = str(value).strip()
    return parsed


def _session_statements(settings: Mapping[str, Any]) -> list[str]:
    return [f"SET SESSION {name} = '{escape_sql_string_literal(value=value)}'" for name, value in settings.items()]


def _arrow_result(cursor: Any) -> pa.Table:
    import pyarrow as pa

    return pa.table({}) if cursor.description is None else cursor.fetch_arrow_table()


class HardchargerReadOnlyError(RuntimeError):
    pass


class HardchargerExtensionUnavailable(RuntimeError):
    pass


class HardchargerIngestHandler(FileFormatHandler):
    def __init__(self, data_source: DataSource, adapter: HardchargerAdapter) -> None:
        self.data_source = data_source
        self.adapter = adapter

    def get_delimiter(self) -> str:
        return "|"

    def load_table(self, table_name: str, file_path: Path, connection: Any, benchmark: Any, logger: Any) -> int:
        return self.load_table_bulk(
            table_name=table_name, file_paths=[file_path], connection=connection, benchmark=benchmark, logger=logger
        )

    def load_table_bulk(
        self, table_name: str, file_paths: list[Path], connection: Any, benchmark: Any, logger: Any
    ) -> int:
        from benchbox.utils.file_format import is_parquet_format

        from .base.arrow_ingest import conform_batches, file_batches, stream_reader

        table = table_name.lower()
        root = file_paths[0]
        if len(file_paths) == 1 and is_ducklake_dir(root):
            return self._copy_from_ducklake(table=table, root=root, connection=connection)
        with closing(thing=connection.cursor()) as cursor:
            cursor.execute(f"SELECT * FROM {_quoted(name=table)} LIMIT 0")
            schema = cursor.fetch_arrow_table().schema
            if len(file_paths) == 1 and is_delta_table_dir(root):
                source = open_delta_table(root).to_pyarrow_dataset().scanner().to_batches()
                return cursor.adbc_ingest(
                    table_name=table,
                    data=stream_reader(schema, conform_batches(source, schema, f"Delta table {root.name}")),
                    mode="append",
                )
            if len(file_paths) == 1 and is_iceberg_directory(root):
                source = open_iceberg_directory(root).scan().to_arrow_batch_reader()
                return cursor.adbc_ingest(
                    table_name=table,
                    data=stream_reader(schema, conform_batches(source, schema, f"Iceberg table {root.name}")),
                    mode="append",
                )
            batches = (
                batch
                for path in file_paths
                for batch in file_batches(
                    path,
                    schema,
                    None
                    if is_parquet_format(path)
                    else resolve_csv_dialect(
                        data_source=self.data_source, table_name=table_name, file_path=path, benchmark=benchmark
                    ),
                )
            )
            return cursor.adbc_ingest(table_name=table, data=stream_reader(schema, batches), mode="append")

    def _copy_from_ducklake(self, table: str, root: Path, connection: Any) -> int:
        alias = self.adapter.attach_ducklake(connection=connection, root=root, replay_on_new_sessions=False)
        relation = _quoted(name=table)
        try:
            ((before,),) = self.adapter._rows(connection=connection, sql=f"SELECT count(*) FROM {relation}")
            self.adapter._rows(
                connection=connection, sql=f"INSERT INTO {relation} SELECT * FROM {alias}.main.{relation}"
            )
            ((after,),) = self.adapter._rows(connection=connection, sql=f"SELECT count(*) FROM {relation}")
            return int(after) - int(before)
        finally:
            if alias not in self.adapter._catalog_attachments:
                self.adapter._rows(connection=connection, sql=f"DETACH IF EXISTS {alias}")


class HardchargerAdapter(PlatformAdapter):
    column_types_sql = "DESCRIBE {table}"
    _tuning_inventory_in_current_schema = True
    marks_server_database = True
    marks_managed_database = True
    driver_isolation_capability = DriverIsolationCapability.FEASIBLE_CLIENT_ONLY
    plan_capture_phase_eligible = True
    reads_duckdb_path_patterns = True
    timing_method = TIMING_METHOD_QUERY_ONLY
    physical_identifier_case = "lower"
    default_fetch_mode = FETCH_MODE_ARROW
    deployment_selected = "self-hosted"
    deployment_selected_class = "self-hosted"
    supports_external_tables = True
    previews_external_views = True
    _supported_tuning_type_names = ()

    def __init__(self, **config: Any) -> None:
        self.session_settings = _parse_session_settings(settings=config.get("session_settings"))
        if "session_settings" in config:
            config["session_settings"] = self.session_settings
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
        self.session_statements = _session_statements(settings=self.session_settings)
        self._engine_receipt = self.resolve_execution_engine(config.get("execution_engine") or DEFAULT_EXECUTION_ENGINE)
        self.engine_statements = _session_statements(settings=self._engine_receipt.applied_native)
        if self.engine_statements and any(
            name.lower() == HARDCHARGER_DISTRIBUTION_SETTING for name in self.session_settings
        ):
            raise ValueError(
                f"session_settings cannot set {HARDCHARGER_DISTRIBUTION_SETTING} when an execution engine is selected"
            )
        self.allow_unverified_reuse = _enabled(value=config.get("allow_unverified_reuse"))
        self._catalog_attachments: dict[str, str] = {}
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
                table_mode=config.get("table_mode"),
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
            for name, statement in zip(self.session_settings, self.session_statements, strict=True):
                try:
                    self._rows(connection=connection, sql=statement)
                except Exception:
                    raise RuntimeError(f"Could not apply Hardcharger session setting {name}") from None
            for statement in self._catalog_attachments.values():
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
                sql="SELECT name, COALESCE(session_value, value) FROM hardcharger_settings() "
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
            "distribution": self._engine_receipt.applied or settings.get(HARDCHARGER_DISTRIBUTION_SETTING),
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
                self._check_pending_load()
                self._rows(connection=connection, sql=f"CREATE SCHEMA IF NOT EXISTS {_quoted(name=self.schema)}")
        if not self._existing_db_decided:
            self._existing_db_decided = True
            try:
                self.handle_existing_database(**connection_config)
                if self.force_recreate:
                    self._check_pending_load()
                    self._drop_benchmark_tables()
            except Exception:
                self._existing_db_decided = False
                raise
        connection = self._connect(schema=self.schema)
        self.log_operation_complete(
            operation="Hardcharger connection", details=f"Hardcharger {self.server_info['hardcharger_version']}"
        )
        return connection

    def _drop_benchmark_tables(self) -> None:
        tables = [name.lower() for name in self._get_expected_tables(getattr(self, "benchmark", None)) or []]
        if not tables:
            return
        with closing(thing=self._connect(schema=self.schema)) as connection:
            for name in reversed(tables):
                kind = "VIEW" if self._relation_type(connection=connection, name=name) == "VIEW" else "TABLE"
                self._rows(connection=connection, sql=f"DROP {kind} IF EXISTS {_quoted(name=name)}")
            existing = {
                name
                for (name,) in self._rows(
                    connection=connection,
                    sql="SELECT lower(table_name) FROM information_schema.tables "
                    "WHERE table_catalog = current_database() AND table_schema = current_schema()",
                )
            }
            metadata = "benchbox_tuning_metadata"
            if metadata in existing:
                for sql in self._clear_tuning_records_statements(metadata, existing, reset_tables=set(tables)):
                    self._rows(connection=connection, sql=sql)

    def _relation_type(self, connection: Any, name: str) -> str | None:
        rows = self._rows(
            connection=connection,
            sql="SELECT table_type FROM information_schema.tables "
            "WHERE table_catalog = current_database() AND table_schema = current_schema() AND lower(table_name) = ?",
            parameters=(name,),
        )
        return rows[0][0] if rows else None

    def _load_extension(self, connection: Any, extension: str) -> None:
        name = validate_sql_identifier(name=extension, context="extension")
        try:
            self._rows(connection=connection, sql=f"LOAD {name}")
        except Exception:
            try:
                self._rows(connection=connection, sql=f"INSTALL {name}")
                self._rows(connection=connection, sql=f"LOAD {name}")
            except Exception as exc:
                raise HardchargerExtensionUnavailable(
                    f"The Hardcharger server could not load its {name} extension "
                    f"({self._redact(text=str(exc))}). Make the extension available to the server, "
                    "or load the data with --table-mode native"
                ) from None

    def attach_ducklake(self, connection: Any, root: Path, *, replay_on_new_sessions: bool) -> str:
        metadata = (root / "metadata.ducklake").resolve()
        alias = f"benchbox_lake_{hashlib.sha256(str(metadata).encode()).hexdigest()[:12]}"
        if alias not in self._catalog_attachments:
            self._load_extension(connection=connection, extension="ducklake")
            statement = (
                f"ATTACH IF NOT EXISTS 'ducklake:{escape_sql_string_literal(value=str(metadata))}' AS {alias} "
                f"(DATA_PATH '{escape_sql_string_literal(value=str(metadata.parent / 'data'))}', READ_ONLY)"
            )
            self._rows(connection=connection, sql=statement)
            if replay_on_new_sessions:
                self._catalog_attachments[alias] = statement
        return alias

    def _external_scan(
        self,
        connection: Any,
        paths: list[Path],
        table: str,
        loaded_extensions: set[str],
        **detection: Any,
    ) -> ExternalScan:
        if len(paths) == 1 and is_ducklake_dir(paths[0]):
            alias = self.attach_ducklake(connection=connection, root=paths[0], replay_on_new_sessions=True)
            return ExternalScan(f"{alias}.main.{_quoted(name=table)}", "ducklake", None)
        scan = detect_external_scan(paths, **detection)
        if scan is None:
            raise RuntimeError(
                "Hardcharger external table mode requires Parquet, Delta, Iceberg, DuckLake "
                f"or delimited text files (TBL/CSV/DAT). Received: {', '.join(map(str, paths))}"
            )
        if scan.extension and scan.extension not in loaded_extensions:
            self._load_extension(connection=connection, extension=scan.extension)
            loaded_extensions.add(scan.extension)
        return scan

    def relation_kinds(self, connection: Any, names: set[str]) -> dict[str, str]:
        rows = self._rows(
            connection=connection,
            sql="SELECT lower(table_name), table_type FROM information_schema.tables "
            "WHERE table_catalog = current_database() AND table_schema = current_schema()",
        )
        return {name: VIEW if table_type == "VIEW" else TABLE for name, table_type in rows if name in names}

    def _replace_view(self, connection: Any, table: str, scan_expression: str) -> int:
        existing = self._relation_type(connection=connection, name=table)
        if existing is not None and existing != "VIEW":
            raise RuntimeError(
                f"Hardcharger schema {self.schema or 'main'} already has a table named {table}. "
                "Use --force to rebuild the benchmark tables or choose another schema"
            )
        self._rows(
            connection=connection,
            sql=f"CREATE OR REPLACE VIEW {_quoted(name=table)} AS SELECT * FROM {scan_expression}",
        )
        ((rows,),) = self._rows(connection=connection, sql=f"SELECT count(*) FROM {_quoted(name=table)}")
        return int(rows)

    def _select_external_sources(self, benchmark: Any, tables: Mapping[str, Any]) -> dict[str, list[Path]]:
        return exact_local_sources(
            tables, platform="hardcharger", formats=FILE_FORMATS | TABLE_FOLDER_FORMATS | {"ducklake"}
        )

    def create_external_tables(
        self, benchmark: Any, connection: Any, data_dir: Path
    ) -> tuple[dict[str, int], float, dict[str, Any] | None]:
        start = mono_time()
        source = resolve_external_data_source(benchmark, Path(data_dir), platform_name="hardcharger", adapter=self)
        table_sources = self._select_external_sources(benchmark, source.tables if source else {})
        if not table_sources:
            raise RuntimeError(f"No external source files found under {data_dir}")
        order = (
            benchmark.get_table_loading_order(list(table_sources))
            if hasattr(benchmark, "get_table_loading_order")
            else sorted(table_sources)
        )
        self.refuse_unwritten_views(self._rows(connection=connection, sql=DUCKDB_VIEWS_SQL), table_sources)
        loaded_extensions: set[str] = set()
        counts: dict[str, int] = {}
        for table_name in order:
            if table_name not in table_sources:
                continue
            table = validate_sql_identifier(name=table_name, context="table name").lower()
            scan = self._external_scan(
                connection,
                table_sources[table_name],
                table,
                loaded_extensions,
                column_names=get_benchmark_column_names(benchmark, table_name),
                data_source=source,
                table_name=table_name,
                benchmark=benchmark,
            )
            self.record_external_format(scan.format)
            counts[table_name] = self._replace_view(connection=connection, table=table, scan_expression=scan.expression)
        return counts, elapsed_seconds(start), None

    def tpcdi_hooks(self) -> Any:
        from benchbox.platforms.hardcharger_tpcdi import HardchargerTPCDIHooks

        return HardchargerTPCDIHooks(self)

    def new_stream_connection(self, connection: Any, *, benchmark_type: str | None = None) -> Any:
        del connection, benchmark_type
        return self._connect(schema=self.schema)

    def _replacement_advice(self, action: str) -> str:
        return ", or re-run with --force datagen (force_recreate=true) to rebuild the benchmark tables."

    def _creation_target(self, connection: Any) -> tuple[str, ...]:
        return self._query_creation_target(connection, "SELECT current_database(), current_schema()") or (
            super()._creation_target(connection)
        )

    def _refuse_loads_written_elsewhere(self, connection: Any, names: set[str], existing: set[str]) -> None:
        self._refuse_elsewhere(
            duckdb_names_written_elsewhere(lambda sql: self._rows(connection=connection, sql=sql), names),
            "an unqualified insert would write to a temporary or attached table, or to another schema",
        )

    def _table_kinds(self, connection: Any) -> dict[str, str]:
        return dict(
            self._rows(
                connection=connection,
                sql="SELECT lower(table_name), table_type FROM information_schema.tables "
                "WHERE table_catalog = current_database() AND table_schema = current_schema()",
            )
        )

    def _get_existing_tables(self, connection: Any) -> list[str]:
        return list(self._table_kinds(connection))

    def _loaded_rows(self, connection: Any, tables: list[str], *, required_kind: str | None = None) -> dict[str, int]:
        kinds = self._table_kinds(connection)
        counts = {}
        for table in {name.lower() for name in tables} & kinds.keys():
            if required_kind is not None and kinds[table] != required_kind:
                continue
            try:
                ((counts[table],),) = self._rows(
                    connection=connection, sql=f"SELECT count(*) FROM {_quoted(name=table)}"
                )
            except Exception:
                if kinds[table] != "VIEW":
                    raise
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
        counts = {
            name.lower(): [entry.row_count for entry in next(iter(table.formats.values()), [])]
            for name, table in tables.items()
        }
        return {name: sum(rows) for name, rows in counts.items() if None not in rows}

    def check_benchmark_tables_exist(self, **connection_config: Any) -> bool:
        del connection_config
        if self.force_recreate or self.table_mode == "external":
            return False
        expected = self._get_expected_tables(getattr(self, "benchmark", None)) or []
        if not expected:
            return False
        with closing(thing=self._connect(schema=self.schema)) as connection:
            loaded = self._loaded_rows(connection=connection, tables=expected, required_kind="BASE TABLE")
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
        statements = split_sql_statements(schema_sql, HARDCHARGER_SQL_DIALECT)
        self.claim_database_for_schema(benchmark, self._raw_schema_connection(connection))
        before = self.tables_before_create(connection, statements)
        for statement in statements:
            self._rows(connection=connection, sql=statement)
            self._record_primitive_ddl(benchmark, connection, statement, before=before)
        return elapsed_seconds(start)

    def load_data(
        self, benchmark: Any, connection: Any, data_dir: Path
    ) -> tuple[dict[str, int], float, dict[str, Any] | None]:
        def ingest_handler(
            file_path: Path, adapter: Any, benchmark: Any, table_name: str, data_source: DataSource
        ) -> HardchargerIngestHandler:
            return HardchargerIngestHandler(data_source=data_source, adapter=self)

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
            from benchbox.platforms.base.result_capture import note_explain_error

            note_explain_error(self._redact(text=str(exc)))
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
        configuration["session_settings"] = self.session_settings or None
        configuration["sql_engine"] = "DuckDB"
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
            "session_settings": sanitize_platform_options(self.session_settings),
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
