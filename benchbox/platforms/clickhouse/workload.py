from __future__ import annotations

import copy
import logging
import os
import re
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from benchbox.core.expected_results.models import row_count_validation_record
from benchbox.core.results.platform_timing import is_throughput_stream_active
from benchbox.core.results.timer_scope import (
    REQUEST_KIND_QUERY,
    RequestLedger,
    excluded_from_query_timer,
    outside_query_timer,
)
from benchbox.core.tuning.introspection import has_order_by_clause
from benchbox.platforms.base.arrow_result import fetch_result
from benchbox.platforms.base.connection_lifecycle import DATABASE_MARKER
from benchbox.platforms.base.data_loading import FileFormatHandler
from benchbox.platforms.base.result_capture import strip_leading_sql_comments
from benchbox.platforms.base.sql_execution import require_count_result
from benchbox.utils.clock import elapsed_seconds, mono_time
from benchbox.utils.cloud_storage import get_cloud_path_info, is_cloud_path
from benchbox.utils.dialect_utils import mask_literals_and_comments, translate_ddl
from benchbox.utils.printing import emit
from benchbox.utils.sql_parsing import find_matching_parenthesis

from .delta_lake import quote_identifier
from .merge_settle import wait_for_merges_to_settle
from .query_rewrites import SESSION_SETTINGS, rewrite_query_for_clickhouse
from .statement_settings import (
    record_failed_settings,
    record_harness_settings,
    record_harness_statement_settings,
    record_user_statement_settings,
    require_attached_settings,
    required_statement_settings,
    user_statement_settings,
)
from .statements import prepare_clickhouse_statements

if TYPE_CHECKING:
    from .delta_lake import DeltaReader

logger = logging.getLogger(__name__)

WIDE_TABLE_COLUMN_THRESHOLD = 500
WIDE_TABLE_PART_SETTINGS = {"min_bytes_for_wide_part": 10_000_000_000, "min_rows_for_wide_part": 100_000_000}
_RESULT_STATEMENT_RE = re.compile(
    r"[\s(]*(?:SELECT|WITH|FROM|VALUES|SHOW|DESC|DESCRIBE|EXPLAIN|EXISTS|CHECK)\b", re.IGNORECASE
)


def _result_statement_index(statements: list[str]) -> int | None:
    if len(statements) == 1:
        return 0
    producing = [
        index
        for index, statement in enumerate(statements)
        if _RESULT_STATEMENT_RE.match(mask_literals_and_comments(statement, "clickhouse"))
    ]
    return producing[-1] if producing else None


def _clickhouse_handler_for(file_path, adapter, benchmark_instance, table_name=None, data_source=None):
    from benchbox.platforms.base.data_loading import (
        ClickHouseNativeHandler,
        DataSource,
        FileFormatRegistry,
        is_delta_table_dir,
        resolve_csv_dialect,
    )

    if is_delta_table_dir(file_path):
        return ClickHouseDeltaHandler(adapter, benchmark_instance)

    base_ext = FileFormatRegistry.get_base_data_extension(file_path)

    if base_ext in (".tbl", ".dat", ".csv"):
        dialect_source = data_source or DataSource(source_type="clickhouse_handler", tables={})
        dialect = resolve_csv_dialect(dialect_source, table_name or file_path.stem, file_path, benchmark_instance)
        return ClickHouseNativeHandler(
            dialect.delimiter,
            adapter,
            benchmark_instance,
            has_header=dialect.has_header,
        )
    elif base_ext == ".parquet":
        return ClickHouseNativeHandler(",", adapter, benchmark_instance)
    return None


class ClickHouseDeltaHandler(FileFormatHandler):
    def __init__(self, adapter: Any, benchmark: Any):
        self.adapter = adapter
        self.benchmark = benchmark

    def get_delimiter(self) -> str:
        return ""

    def load_table(self, table_name: str, file_path: Path, connection: Any, benchmark: Any, logger: Any) -> int:
        from benchbox.platforms.base.data_loading import ClickHouseNativeHandler, validate_sql_identifier

        validated_table = validate_sql_identifier(table_name, "table name")
        reader = self.adapter.delta_reader_for(connection, str(file_path))
        if reader.kind == "native":
            database = str(connection.execute("SELECT currentDatabase()")[0][0])
            target = f"{quote_identifier(database)}.{validated_table}"
            load_query = f"INSERT INTO {target} SELECT * FROM {reader.source_sql}"
            before_result = connection.execute(f"SELECT COUNT(*) FROM {target}")
            before = before_result[0][0] if before_result and before_result[0] else 0
            connection.execute(load_query)
            after_result = connection.execute(f"SELECT COUNT(*) FROM {target}")
            after = after_result[0][0] if after_result and after_result[0] else 0
            return after - before
        import tempfile

        from benchbox.utils.delta_export import export_delta_to_parquet

        with tempfile.TemporaryDirectory(prefix="benchbox_delta_snapshot_") as tmp_dir:
            result = export_delta_to_parquet(file_path, tmp_dir)
            parquet_handler = ClickHouseNativeHandler(",", self.adapter, benchmark or self.benchmark)
            return parquet_handler.load_table_bulk(
                table_name, [Path(p) for p in result.parquet_files], connection, benchmark, logger
            )


_CHDB_DIRECTORY_ENTRIES = frozenset(
    {
        ".DS_Store",
        "access",
        "data",
        "flags",
        "format_schemas",
        "metadata",
        "metadata_dropped",
        "preprocessed_configs",
        "status",
        "store",
        "tmp",
        "user_defined",
        "user_files",
        "user_scripts",
    }
)


class ClickHouseWorkloadMixin:
    def _reset_run_scoped_state(self) -> None:
        super()._reset_run_scoped_state()
        self._merge_settle_result = None
        self._merge_settle_timeout_seconds = 0.0

    def create_schema(self, benchmark, connection: Any) -> float:
        start_time = mono_time()

        enable_primary_keys, enable_foreign_keys = self._get_constraint_configuration()
        self._log_constraint_configuration(enable_primary_keys, enable_foreign_keys)

        try:
            effective_config = self.get_effective_tuning_configuration()
            schema_config = copy.deepcopy(effective_config)
            if schema_config is not None:
                schema_config.primary_keys.enabled = True
            schema_sql = benchmark.get_create_tables_sql(
                dialect="duckdb",
                tuning_config=schema_config,
            )
            nullable_columns_by_table = self._get_nullable_columns_by_table(benchmark)
            schema_tables = self._get_schema_table_names(benchmark)
            existing = self._require_no_existing_schema_tables(connection, schema_tables)

            table_tunings = None
            if self.tuning_enabled and effective_config is not None:
                table_tunings = effective_config.table_tunings

            primary_keys_enabled = effective_config.primary_keys.enabled if effective_config else True

            statements = [
                statement
                for statement in (strip_leading_sql_comments(stmt) for stmt in schema_sql.split(";"))
                if statement
            ]

            prepared_statements = []
            for statement in statements:
                table_name = self._extract_table_name(statement)
                optimized = self._translate_schema_statement(
                    statement,
                    table_tunings,
                    nullable_columns=self._resolve_nullable_columns(
                        statement, table_name, nullable_columns_by_table, schema_tables, table_tunings
                    ),
                    primary_keys_enabled=primary_keys_enabled,
                )
                prepared_statements.append((statement, table_name, optimized))

            for statement, table_name, optimized in prepared_statements:
                connection.execute(optimized)
                self._record_primitive_ddl(benchmark, connection, optimized, before=existing)
                self._record_tuned_sort_key_op(statement, optimized, table_name, table_tunings)
                self._record_primary_key_order_op(statement, optimized, table_name, table_tunings, effective_config)
                self.logger.debug(f"Executed schema statement: {optimized[:100]}...")

            self.logger.info(f"Schema created (PKs: {enable_primary_keys}, FKs: {enable_foreign_keys})")

        except Exception as e:
            self.logger.error(f"Schema creation failed: {e}")
            raise

        return elapsed_seconds(start_time)

    def _require_no_existing_schema_tables(self, connection: Any, schema_tables: set[str]) -> set[str]:
        existing = {name.lower() for name in self._get_existing_tables(connection)}
        clashes = sorted(existing & {name.lower() for name in schema_tables})
        if clashes:
            raise RuntimeError(
                f"Refusing to create the schema: table(s) {', '.join(clashes)} already exist in database "
                f"'{getattr(self, 'database', 'default')}', and no table was created. Use an empty database"
                f"{self._replacement_advice('drop and recreate it')}"
            )
        return existing

    def _translate_schema_statement(
        self,
        statement: str,
        table_tunings: dict[str, Any] | None = None,
        *,
        nullable_columns: set[str] | None = None,
        primary_keys_enabled: bool = True,
    ) -> str:
        if not statement.upper().startswith("CREATE TABLE"):
            return statement

        table_name = self._extract_table_name(statement)
        tuning_clauses = self._resolve_tuned_ddl_clauses(
            statement,
            table_tunings,
            primary_key_columns=self._extract_primary_key_columns(statement) if primary_keys_enabled else None,
        )
        layout: dict[str, Any] = {"engine": "MergeTree()"}
        if tuning_clauses is not None:
            for option, expression in (
                ("partition_by", tuning_clauses.partition_by),
                ("sort_by", tuning_clauses.sort_by),
                ("primary_key", tuning_clauses.primary_key),
            ):
                if expression:
                    layout[option] = [expression]
        layout["nullable_columns"] = sorted(nullable_columns or ())
        if len(self._ddl_column_name_map(statement)) >= WIDE_TABLE_COLUMN_THRESHOLD:
            layout["properties"] = dict(WIDE_TABLE_PART_SETTINGS)
        try:
            statements = translate_ddl(
                statement,
                "clickhouse",
                source_dialect="duckdb",
                type_map={"TIME": "String"},
                default_layout=layout,
            )
        except ValueError as exc:
            raise ValueError(f"table {table_name!r}: {exc}") from exc
        return "; ".join(statements)

    def _record_tuned_sort_key_op(
        self,
        original_statement: str,
        executed_statement: str,
        table_name: str | None,
        table_tunings: dict[str, Any] | None,
    ) -> None:
        try:
            if not (getattr(self, "tuning_enabled", False) and table_tunings):
                return
            if has_order_by_clause(original_statement):
                return
            tuning_clauses = self._resolve_tuned_ddl_clauses(original_statement, table_tunings)
            if tuning_clauses is None:
                return
            tuned_sort = bool(tuning_clauses.sort_by)
            tuned_partition = bool(tuning_clauses.partition_by)
            if not (tuned_sort or tuned_partition):
                return
            ledger = getattr(self, "_applied_tuning_ledger", None)
            if ledger is None:
                self.logger.debug("clickhouse tuned key ledger record skipped: no applied-tuning ledger on adapter")
                return
            from benchbox.core.tuning.applied_ledger import PHASE_DDL

            if tuned_sort and tuned_partition:
                mechanism = "table_keys"
            elif tuned_sort:
                mechanism = "sort_key"
            else:
                mechanism = "partition_key"
            ledger.record(
                executed_statement,
                PHASE_DDL,
                mechanism=mechanism,
                table=table_name,
            )
        except Exception as exc:
            self.logger.debug("clickhouse tuned key ledger record degraded: %s", exc)

    def _record_primary_key_order_op(
        self,
        original_statement: str,
        executed_statement: str,
        table_name: str | None,
        table_tunings: dict[str, Any] | None,
        effective_config: Any,
    ) -> None:
        try:
            if not getattr(self, "tuning_enabled", False) or effective_config is None:
                return
            if not effective_config.primary_keys.enabled or has_order_by_clause(original_statement):
                return
            tuning_clauses = self._resolve_tuned_ddl_clauses(original_statement, table_tunings)
            if tuning_clauses is not None and (tuning_clauses.sort_by or tuning_clauses.partition_by):
                return
            if not self._extract_primary_key_columns(original_statement):
                return
            ledger = getattr(self, "_applied_tuning_ledger", None)
            if ledger is None:
                return
            from benchbox.core.tuning.applied_ledger import PHASE_DDL

            ledger.record(executed_statement, PHASE_DDL, mechanism="primary_key_order_by", table=table_name)
        except Exception as exc:
            self.logger.debug("clickhouse primary-key ledger record degraded: %s", exc)

    @staticmethod
    def _extract_table_name(statement: str) -> str | None:
        import re

        match = re.search(r"CREATE TABLE(?:\s+IF NOT EXISTS)?\s+([A-Za-z_]\w*)", statement, re.IGNORECASE)
        return match.group(1) if match else None

    def _resolve_nullable_columns(
        self,
        statement: str,
        table_name: str | None,
        nullable_by_table: dict[str, set[str]],
        schema_tables: set[str],
        table_tunings: dict[str, Any] | None,
    ) -> set[str]:
        if not table_name:
            return set()
        key = table_name.lower()
        not_null = self._ddl_not_null_columns(statement)
        if key in nullable_by_table:
            return nullable_by_table[key] - not_null
        if key in schema_tables:
            return set()
        tuned_expressions = self._tuned_expressions(statement, table_tunings)
        return {
            name
            for name in self._ddl_column_name_map(statement)
            if name not in not_null
            and not any(
                re.search(rf"\b{re.escape(name)}\b", expression, re.IGNORECASE) for expression in tuned_expressions
            )
        }

    def _tuned_expressions(self, statement: str, table_tunings: dict[str, Any] | None) -> list[str]:
        clauses = self._resolve_tuned_ddl_clauses(
            statement,
            table_tunings,
            primary_key_columns=self._extract_primary_key_columns(statement),
        )
        if clauses is None:
            return []
        return [
            str(expression) for expression in (clauses.partition_by, clauses.sort_by, clauses.primary_key) if expression
        ]

    @staticmethod
    def _get_schema_table_names(benchmark: Any) -> set[str]:
        schema_getter = getattr(benchmark, "get_schema", None)
        if not callable(schema_getter):
            return set()
        schema = schema_getter()
        if not isinstance(schema, dict):
            return set()
        names: set[str] = set()
        for table_name, table_schema in schema.items():
            columns = (
                table_schema.get("columns")
                if isinstance(table_schema, dict)
                else getattr(table_schema, "columns", None)
            )
            if isinstance(columns, dict):
                structured = bool(columns)
            elif isinstance(columns, (list, tuple)):
                structured = any(
                    isinstance(column.get("name") if isinstance(column, dict) else getattr(column, "name", None), str)
                    for column in columns
                )
            else:
                structured = False
            if structured:
                names.add(str(table_name).lower())
        return names

    @staticmethod
    def _get_nullable_columns_by_table(benchmark: Any) -> dict[str, set[str]]:
        schema_getter = getattr(benchmark, "get_schema", None)
        if not callable(schema_getter):
            return {}
        schema = schema_getter()
        if not isinstance(schema, dict):
            return {}

        nullable_by_table: dict[str, set[str]] = {}
        for table_name, table_schema in schema.items():
            if isinstance(table_schema, dict):
                columns = table_schema.get("columns")
                table_primary_keys = {str(name).lower() for name in table_schema.get("primary_key", [])}
            else:
                columns = getattr(table_schema, "columns", None)
                table_primary_keys = set()

            if isinstance(columns, dict):
                column_items = [(name, spec) for name, spec in columns.items()]
            elif isinstance(columns, (list, tuple)):
                column_items = []
                for column in columns:
                    name = column.get("name") if isinstance(column, dict) else getattr(column, "name", None)
                    column_items.append((name, column))
            else:
                continue

            nullable_columns: set[str] = set()
            for raw_name, column in column_items:
                if not isinstance(raw_name, str):
                    continue
                if isinstance(column, dict):
                    is_nullable = column.get("nullable", True)
                    is_primary_key = column.get("primary_key", False)
                else:
                    is_nullable = getattr(column, "nullable", True)
                    is_primary_key = getattr(column, "primary_key", False)
                column_name = raw_name.lower()
                if bool(is_nullable) and not bool(is_primary_key) and column_name not in table_primary_keys:
                    nullable_columns.add(column_name)

            if nullable_columns:
                nullable_by_table[str(table_name).lower()] = nullable_columns

        return nullable_by_table

    @staticmethod
    def _top_level_column_spans(body: str) -> list[tuple[int, int]]:
        spans: list[tuple[int, int]] = []
        start = 0
        depth = 0
        quote: str | None = None
        index = 0
        while index < len(body):
            char = body[index]
            if quote is not None:
                if char == quote:
                    if index + 1 < len(body) and body[index + 1] == quote:
                        index += 2
                        continue
                    quote = None
            elif char in {"'", '"', "`"}:
                quote = char
            elif char == "-" and body[index + 1 : index + 2] == "-":
                end = body.find("\n", index)
                index = len(body) if end == -1 else end
                continue
            elif char == "/" and body[index + 1 : index + 2] == "*":
                end = body.find("*/", index + 2)
                index = len(body) if end == -1 else end + 2
                continue
            elif char in "([":
                depth += 1
            elif char in ")]":
                depth -= 1
            elif char == "," and depth == 0:
                spans.append((start, index))
                start = index + 1
            index += 1
        spans.append((start, len(body)))
        return spans

    def _resolve_tuned_ddl_clauses(
        self,
        statement: str,
        table_tunings: dict[str, Any] | None,
        primary_key_columns: list[str] | None = None,
    ):
        if not table_tunings:
            return None

        import re

        match = re.search(r"CREATE TABLE(?:\s+IF NOT EXISTS)?\s+(\w+)", statement, re.IGNORECASE)
        if not match:
            return None
        table_name = match.group(1)

        table_tuning = None
        for configured_name, configured_tuning in table_tunings.items():
            if str(configured_name).upper() == table_name.upper():
                table_tuning = configured_tuning
                break

        if table_tuning is None or not table_tuning.has_any_tuning():
            return None

        from benchbox.core.tuning.generators.clickhouse import ClickHouseDDLGenerator

        generator = ClickHouseDDLGenerator()
        clauses = generator.generate_tuning_clauses(table_tuning, primary_key_columns=primary_key_columns or None)
        if clauses.is_empty():
            return None
        self._normalize_tuning_clause_identifiers(statement, clauses)
        return clauses

    @classmethod
    def _normalize_tuning_clause_identifiers(cls, statement: str, tuning_clauses: Any) -> None:
        import re

        column_names = cls._ddl_column_name_map(statement)
        if not column_names:
            return

        identifier = re.compile(r"[A-Za-z_]\w*")
        for attribute in ("partition_by", "sort_by", "order_by", "cluster_by", "primary_key"):
            expression = getattr(tuning_clauses, attribute, None)
            if expression:
                setattr(
                    tuning_clauses,
                    attribute,
                    identifier.sub(lambda match: column_names.get(match.group(0).lower(), match.group(0)), expression),
                )

    @classmethod
    def _ddl_column_name_map(cls, statement: str) -> dict[str, str]:
        import re

        create_match = re.search(r"CREATE TABLE(?:\s+IF NOT EXISTS)?\s+[A-Za-z_]\w*\s*\(", statement, re.IGNORECASE)
        if create_match is None:
            return {}
        open_index = statement.find("(", create_match.start())
        close_index = find_matching_parenthesis(statement, open_index)
        body = statement[open_index + 1 : close_index]
        names: dict[str, str] = {}
        for start, end in cls._top_level_column_spans(body):
            segment = body[start:end]
            match = re.match(r'^\s*(?:"(?P<quoted>[^"]+)"|(?P<plain>[A-Za-z_]\w*))\s+', segment)
            if match is None:
                continue
            name = match.group("quoted") or match.group("plain")
            if name.upper() not in {"PRIMARY", "FOREIGN", "UNIQUE", "CHECK", "CONSTRAINT"}:
                names[name.lower()] = name
        return names

    @classmethod
    def _ddl_not_null_columns(cls, statement: str) -> set[str]:
        import re

        create_match = re.search(r"CREATE TABLE(?:\s+IF NOT EXISTS)?\s+[A-Za-z_]\w*\s*\(", statement, re.IGNORECASE)
        if create_match is None:
            return set()
        open_index = statement.find("(", create_match.start())
        close_index = find_matching_parenthesis(statement, open_index)
        body = statement[open_index + 1 : close_index]
        not_null: set[str] = set()
        for start, end in cls._top_level_column_spans(body):
            segment = body[start:end]
            match = re.match(r'^\s*(?:"(?P<quoted>[^"]+)"|(?P<plain>[A-Za-z_]\w*))\s+', segment)
            if match is None:
                continue
            name = (match.group("quoted") or match.group("plain")).lower()
            if name.upper() in {"PRIMARY", "FOREIGN", "UNIQUE", "CHECK", "CONSTRAINT"}:
                continue
            if re.search(r"\bNOT\s+NULL\b", segment, re.IGNORECASE):
                not_null.add(name)
        return not_null

    def _extract_primary_key_columns(self, statement: str) -> list[str]:
        import re

        pk_columns = []

        inline_pk_pattern = r"(\w+)\s+\w+(?:\((?:[^()]+|\([^)]*\))*\))?\s+PRIMARY\s+KEY"
        inline_matches = re.findall(inline_pk_pattern, statement, re.IGNORECASE)
        pk_columns.extend(inline_matches)

        composite_pk_pattern = r"PRIMARY\s+KEY\s*\(\s*([^)]+)\s*\)"
        composite_matches = re.findall(composite_pk_pattern, statement, re.IGNORECASE)
        for match in composite_matches:
            cols = [col.strip() for col in match.split(",")]
            pk_columns.extend(cols)

        return pk_columns

    def load_data(
        self, benchmark, connection: Any, data_dir: Path
    ) -> tuple[dict[str, int], float, dict[str, Any] | None]:
        from benchbox.platforms.base.data_loading import DataLoader

        if is_cloud_path(str(data_dir)):
            path_info = get_cloud_path_info(str(data_dir))
            self.log_verbose(f"Loading data from cloud storage: {path_info['provider']} bucket '{path_info['bucket']}'")
            emit(f"  Loading data from {path_info['provider']} cloud storage")

        def clickhouse_handler_factory(file_path, adapter, benchmark_instance, table_name=None, data_source=None):
            return _clickhouse_handler_for(file_path, adapter, benchmark_instance, table_name, data_source)

        loader = DataLoader(
            adapter=self,
            benchmark=benchmark,
            connection=connection,
            data_dir=data_dir,
            handler_factory=clickhouse_handler_factory,
            tuning_config=self.unified_tuning_configuration if self.tuning_enabled else None,
        )
        self._merge_settle_result = None
        self._merge_settle_timeout_seconds = 0.0
        table_stats, loading_time = loader.load()
        if self.deployment_mode in ("server", "local"):
            self._settle_background_merges(connection)
        return table_stats, loading_time, None

    def record_load_settings(self, insert_format: str, settings: dict[str, Any]) -> None:
        record_harness_settings(getattr(self, "_applied_tuning_ledger", None), f"load {insert_format}", settings)

    def build_merge_settle_phase(self) -> Any:
        from benchbox.core.results.models import MergeSettlePhase

        settled = getattr(self, "_merge_settle_result", None)
        if settled is None:
            return None
        return MergeSettlePhase(
            settled=settled.settled,
            waited_seconds=settled.waited_seconds,
            active_parts=settled.active_parts,
            timeout_seconds=getattr(self, "_merge_settle_timeout_seconds", 0.0),
        )

    def _settle_background_merges(self, connection: Any) -> None:
        from benchbox.platforms.clickhouse.merge_settle import MERGE_SETTLE_TIMEOUT_SECONDS, MergeSettleResult

        started = mono_time()
        try:
            result = wait_for_merges_to_settle(connection)
        except Exception as exc:
            logger.warning("Could not check ClickHouse background merges after load: %s", exc)
            self._merge_settle_result = MergeSettleResult(False, elapsed_seconds(started), None)
            self._merge_settle_timeout_seconds = MERGE_SETTLE_TIMEOUT_SECONDS
            return
        self._merge_settle_result = result
        self._merge_settle_timeout_seconds = MERGE_SETTLE_TIMEOUT_SECONDS
        if not result.settled:
            logger.warning(
                "ClickHouse background merges had not settled after %.0fs (%d active parts); "
                "query timings may include merge activity",
                result.waited_seconds,
                result.active_parts,
            )
            return
        if result.waited_seconds >= 1.0:
            emit(f"  Background merges settled after {result.waited_seconds:.1f}s ({result.active_parts} active parts)")

    def unlisted_objects_in_database(self, connection: Any) -> list[str]:
        if self.deployment_mode != "local":
            return []
        rows = connection.execute(
            "SELECT database, name FROM system.tables WHERE database <> currentDatabase() "
            "AND database NOT IN ('system', 'INFORMATION_SCHEMA', 'information_schema')"
        )
        found = [f"{database}.{name}" for database, name in rows if not name.startswith(".inner")]
        directory = getattr(connection, "db_path", None)
        if directory and os.path.isdir(directory):
            found += sorted(set(os.listdir(directory)) - _CHDB_DIRECTORY_ENTRIES)
        return found

    def _creation_target(self, connection: Any) -> tuple[str, ...]:
        rows = connection.execute("SELECT currentDatabase()")
        row = next(iter(rows), None) if isinstance(rows, Iterable) else None
        if isinstance(row, (tuple, list)) and isinstance(row[0], str):
            return (row[0],)
        return super()._creation_target(connection)

    def _get_existing_tables(self, connection) -> list[str]:
        if self.deployment_mode != "local":
            result = connection.execute("SELECT name FROM system.tables WHERE database = currentDatabase()")
            return [row[0].lower() for row in result] if result else []
        tables = []
        for row in connection.execute("SHOW TABLES") or []:
            tables.append(str(row[0] if isinstance(row, (list, tuple)) else row).lower())
        return [table for table in tables if table != DATABASE_MARKER and not table.startswith(".inner")]

    def get_table_row_count(self, connection: Any, table: str) -> int:
        result = connection.execute(f"SELECT COUNT(*) FROM {table}")
        return int(require_count_result(result, table)[0][0])

    def delta_native_registration(self, connection: Any) -> bool:
        from .delta_lake import delta_engine_probe_sql, delta_function_probe_sql, has_native_delta_registration

        function_rows = connection.execute(delta_function_probe_sql()) or []
        engine_rows = connection.execute(delta_engine_probe_sql()) or []
        return has_native_delta_registration(
            [str(row[0]) for row in function_rows],
            [str(row[0]) for row in engine_rows],
        )

    def delta_reader_for(self, connection: Any, location: str) -> DeltaReader:
        from .delta_lake import (
            delta_engine_probe_sql,
            delta_function_probe_sql,
            has_local_delta_registration,
            has_native_delta_registration,
            resolve_delta_reader,
        )

        function_rows = connection.execute(delta_function_probe_sql()) or []
        engine_rows = connection.execute(delta_engine_probe_sql()) or []
        functions = [str(row[0]) for row in function_rows]
        engines = [str(row[0]) for row in engine_rows]
        return resolve_delta_reader(
            location,
            native_available=has_native_delta_registration(functions, engines),
            local_native_available=has_local_delta_registration(functions),
        )

    def _get_constraint_configuration(self) -> tuple[bool, bool]:
        effective_config = self.get_effective_tuning_configuration()

        enable_primary_keys = True

        enable_foreign_keys = effective_config.foreign_keys.enabled if effective_config else False

        return enable_primary_keys, enable_foreign_keys

    def _validate_data_integrity(
        self,
        benchmark: Any,
        connection: Any,
        table_stats: dict[str, int],
    ) -> tuple[str, dict[str, Any]]:
        validation_details: dict[str, Any] = {}

        try:
            execute_fn = getattr(connection, "execute", None)
            if not callable(execute_fn):
                raise TypeError("ClickHouse connection must expose an execute() method")

            accessible_tables = []
            inaccessible_tables = []

            for table_name in table_stats:
                try:
                    execute_fn(f"SELECT 1 FROM {table_name} LIMIT 1")
                    accessible_tables.append(table_name)
                except Exception as e:
                    self.logger.debug(f"Table {table_name} inaccessible: {e}")
                    inaccessible_tables.append(table_name)

            if inaccessible_tables:
                validation_details["inaccessible_tables"] = inaccessible_tables
                validation_details["constraints_enabled"] = False
                return "FAILED", validation_details
            else:
                validation_details["accessible_tables"] = accessible_tables
                validation_details["constraints_enabled"] = True
                return "PASSED", validation_details

        except Exception as e:
            validation_details["constraints_enabled"] = False
            validation_details["integrity_error"] = str(e)
            return "FAILED", validation_details

    @excluded_from_query_timer
    def _apply_result_validation(self, result_dict: dict[str, Any], query_id: str, rows: Any) -> None:
        from benchbox.platforms.base.result_capture import apply_materialized_result_validation

        apply_materialized_result_validation(result_dict, query_id, rows)

    def prepare_sql_for_execution(self, sql: str) -> str:
        return rewrite_query_for_clickhouse(sql)

    def _harness_settings(
        self, benchmark_type: str | None, query_id: str, user_settings: dict[str, str | int | float]
    ) -> dict[str, str | int]:
        required = required_statement_settings(benchmark_type, query_id, self.deployment_mode)
        return {name: value for name, value in required.items() if name not in user_settings}

    def _query_fetchers(self, connection: Any, statements: list[str], ledger: RequestLedger):
        statement_ids = [self.new_statement_id() for _ in statements]
        for stmt_id in statement_ids:
            ledger.add_request(REQUEST_KIND_QUERY, stmt_id)
        result_index = _result_statement_index(statements)

        def rows() -> list[Any]:
            result = None
            for index, (stmt, stmt_id) in enumerate(zip(statements, statement_ids)):
                options = {"query_id": stmt_id} if stmt_id else {}
                fetched = connection.execute(stmt, **options)
                if index == result_index:
                    result = fetched
            return result or []

        def arrow() -> Any:
            result = None
            for index, stmt in enumerate(statements):
                fetched = connection.execute_arrow(stmt)
                if index == result_index:
                    result = fetched
            return fetched.slice(length=0) if result is None else result

        return rows, arrow if hasattr(connection, "execute_arrow") and not any(statement_ids) else None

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
        start_time = None
        ledger_for_settings = getattr(self, "_applied_tuning_ledger", None)
        with outside_query_timer():
            user_settings = user_statement_settings(self.user_tuning_configuration(), benchmark_type, query_id)
        try:
            with outside_query_timer():
                harness_settings = self._harness_settings(benchmark_type, query_id, user_settings)
                additional_settings = {**harness_settings, **user_settings}
                transformed_query = rewrite_query_for_clickhouse(query, additional_settings)
                statements = prepare_clickhouse_statements(transformed_query) or [transformed_query]
                session_applied = require_attached_settings(statements, additional_settings, SESSION_SETTINGS)
                if getattr(self, "dry_run_mode", False):
                    for statement in statements:
                        self.capture_sql(statement, "query", None)
                    return self._build_dry_run_result(query_id)
                ledger = RequestLedger()
                rows, arrow = self._query_fetchers(connection, statements, ledger)
            start_time = mono_time()
            fetched = fetch_result(self.fetch_mode, fetch_rows=rows, fetch_arrow=arrow)
            execution_time = elapsed_seconds(start_time)
            actual_row_count = fetched.row_count

            validation_result = None
            if validate_row_count and benchmark_type:
                validation_result = self._validate_row_count_and_log(
                    benchmark_type, query_id, actual_row_count, scale_factor, stream_id
                )

                if not validation_result.is_valid:
                    if user_settings:
                        record_failed_settings(ledger_for_settings, benchmark_type, query_id, user_settings, "RowCount")
                    return {
                        "query_id": query_id,
                        "status": "FAILED",
                        "execution_time_seconds": execution_time,
                        "rows_returned": actual_row_count,
                        "row_count_validation": {
                            "expected": validation_result.expected_row_count,
                            "actual": actual_row_count,
                            "status": "FAILED",
                            "error": validation_result.error_message,
                        },
                        "error": validation_result.error_message,
                        "first_row": fetched.first_row,
                        "fetch_mode": fetched.fetch_mode,
                        "translated_query": None,
                    }

            result_dict = {
                "query_id": query_id,
                "status": "SUCCESS",
                "execution_time_seconds": execution_time,
                "rows_returned": actual_row_count,
                "first_row": fetched.first_row,
                "fetch_mode": fetched.fetch_mode,
                "translated_query": None,
            }

            if validation_result:
                result_dict["row_count_validation"] = row_count_validation_record(validation_result, actual_row_count)

            self._apply_result_validation(result_dict, query_id, fetched.rows)
            in_stream = is_throughput_stream_active()
            timing_fields = self.timing_fields_for(
                connection, ledger, rows=fetched.rows, elapsed_seconds=execution_time, is_throughput=in_stream
            )
            result_dict.update(timing_fields)

        except Exception as e:
            execution_time = elapsed_seconds(start_time) if start_time is not None else 0.0
            error_type = type(e).__name__
            error_message = str(e) or repr(e) or error_type
            if user_settings:
                error_message = record_failed_settings(
                    ledger_for_settings, benchmark_type, query_id, user_settings, error_type
                )

            return {
                "query_id": query_id,
                "status": "FAILED",
                "execution_time_seconds": execution_time,
                "rows_returned": 0,
                "error": error_message,
                "error_type": error_type,
            }

        self._merge_plan_capture_into_result(result_dict, connection, transformed_query, query_id)
        if result_dict["status"] == "SUCCESS":
            if session_applied:
                record_harness_settings(ledger_for_settings, "query compatibility", SESSION_SETTINGS)
            record_harness_statement_settings(ledger_for_settings, benchmark_type, query_id, harness_settings)
            record_user_statement_settings(ledger_for_settings, benchmark_type, query_id, user_settings)
        elif user_settings:
            record_failed_settings(ledger_for_settings, benchmark_type, query_id, user_settings, "ResultValidation")
        return result_dict


__all__ = ["ClickHouseWorkloadMixin"]
