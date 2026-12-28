from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any, Union

from benchbox.base import BaseBenchmark
from benchbox.core.data_organization.config import DataOrganizationConfig
from benchbox.core.tpcds.compliance import validate_tpcds_scale
from benchbox.core.tpcds_obt.queries import TPCDSOBTQueryManager
from benchbox.core.tpcds_obt.schema import (
    CHANNELS as SUPPORTED_CHANNELS,
    OBT_TABLE_NAME,
    get_coverage,
    get_obt_columns,
    get_schema_version,
)
from benchbox.utils.cloud_storage import normalize_output_dir
from benchbox.utils.datagen_backend import (
    LAST_RELEASE_WITH_SOURCE_BUILD,
    NATIVE_BACKEND_NAME,
    BoundDatagenBackend,
    DatagenBackendError,
    require_native_only_backend,
    resolve_backend_output_dir,
    resolve_bound_backend,
)
from benchbox.utils.datagen_contract import recorded_output_stamp
from benchbox.utils.datagen_manifest import read_source_manifest
from benchbox.utils.datagen_version import compute_obt_identity_hash
from benchbox.utils.generation_marker import generation_in_progress
from benchbox.utils.native_datagen import (
    DATA_ORGANIZATION_ENV,
    PARQUET_ROW_GROUP_ROWS,
    NativeObtGeneration,
    bind_default_datagen_backend,
    binding_plain_output,
    inherit_datagen_binding,
    moved_file,
    read_parquet_writer,
    write_native_obt,
)
from benchbox.utils.organized_publication import (
    owned_table_paths,
    publishing_files,
    refuse_unlisted_files,
    remove_replaced_files,
    retire_manifest,
)
from benchbox.utils.path_utils import get_benchmark_runs_datagen_path

logger = logging.getLogger(__name__)


_DERIVED_TABLE_ALIAS_DIALECTS = frozenset({"doris", "starrocks"})
_POSTGRES_ALIAS_ORDER_QUERY_IDS = frozenset({36, 70, 86})
_POSTGRES_ROUND_QUERY_IDS = frozenset({2, 78})
_SPARK_ALIAS_ORDER_QUERY_IDS = frozenset({36, 70, 86})
_SPARK_IN_SUBQUERY_JOIN_QUERY_IDS = frozenset({45})

_CLICKHOUSE_OBT_REWRITES = {
    41: ("positive_count_subquery_to_exists", "factor_common_conjuncts", "correlated_exists_to_in"),
    44: ("decorrelate_subqueries",),
    47: ("alias_qualified_projections",),
    57: ("alias_qualified_projections",),
    66: ("qualify_alias_shadowed_columns",),
}


_SOURCE_PARTS = "source_parts_requested"


class OBTCoverageError(RuntimeError):
    pass


def _reject_source_dir(value: Any) -> None:
    if value is None:
        return
    raise ValueError(
        "tpcds_source_dir is no longer supported: tpcds_obt is generated directly by benchbox-datagen and never "
        "reads TPC-DS source files. Use output_dir to choose where the OBT is written. "
        f"The last BenchBox release that accepts tpcds_source_dir is {LAST_RELEASE_WITH_SOURCE_BUILD}."
    )


class TPCDSOBTBenchmark(BaseBenchmark):
    GENERATES_OWN_OUTPUT = True
    REQUIRED_LOADED_TABLES = ("tpcds_sales_returns_obt",)

    def __init__(
        self,
        scale_factor: float = 1.0,
        output_dir: Union[str, Path] | None = None,
        tpcds_source_dir: Union[str, Path] | None = None,
        force_regenerate: bool = False,
        dimension_mode: str = "full",
        channels: list[str] | None = None,
        output_format: str = "parquet",
        **kwargs: Any,
    ) -> None:
        super().__init__(scale_factor=scale_factor, **kwargs)

        validate_tpcds_scale(scale_factor)
        _reject_source_dir(tpcds_source_dir)

        self._name = "TPC-DS One Big Table Benchmark"
        self._version = "0.3"
        self._description = (
            "TPC-DS benchmark adapted to a single wide One Big Table with sales + returns merged across channels."
        )

        self._default_output_dir: str | None = None
        self.output_dir = normalize_output_dir(output_dir) if output_dir else None

        self.force_regenerate = force_regenerate
        self.dimension_mode = dimension_mode
        self.channels = channels or list(SUPPORTED_CHANNELS)
        self.output_format = output_format
        self._data_organization_config = kwargs.get("data_organization")

        self._query_manager: TPCDSOBTQueryManager | None = None
        self.tables: dict[str, list[Path]] = {}
        self.manifest: Path | None = None
        self._effective_output_format: str | None = None

        if kwargs.get("compress_data"):
            raise DatagenBackendError(
                "Benchmark 'tpcds_obt' does not support delimited compression: it writes a single OBT output "
                "without TPC-DS source files. Remove the compression setting."
            )
        self._validate_source_layout()
        require_native_only_backend("tpcds_obt", scale_factor=scale_factor)
        bind_default_datagen_backend(self, "tpcds_obt")
        self._resolve_default_output_dir()

    def _resolve_default_output_dir(self) -> None:
        if self.output_dir is not None and str(self.output_dir) != self._default_output_dir:
            return
        bound_backend = resolve_bound_backend(self)
        self.output_dir = resolve_backend_output_dir(
            get_benchmark_runs_datagen_path("tpcds_obt", self.scale_factor),
            "tpcds_obt",
            backend=bound_backend.name,
            scale_factor=self.scale_factor,
        )
        self._default_output_dir = str(self.output_dir)

    @property
    def tpcds_source_dir(self) -> None:
        return None

    @tpcds_source_dir.setter
    def tpcds_source_dir(self, value: Any) -> None:
        _reject_source_dir(value)

    @property
    def query_manager(self) -> TPCDSOBTQueryManager:
        if self._query_manager is None:
            self._query_manager = inherit_datagen_binding(TPCDSOBTQueryManager(), self)
        return self._query_manager

    def get_data_source_benchmark(self) -> str:
        return "tpcds"

    def _validate_source_layout(self) -> int:
        config = self._data_organization_config
        raw = os.getenv(DATA_ORGANIZATION_ENV)
        if config is None and not raw:
            return 1
        try:
            if config is None:
                config = json.loads(raw or "")
            if not isinstance(config, DataOrganizationConfig):
                config = DataOrganizationConfig.from_dict(config)
            if (
                config.output_format != "parquet"
                or config.row_group_size != PARQUET_ROW_GROUP_ROWS
                or config.to_dict().keys() - {"parts", "output_format", "compression", "row_group_size"}
            ):
                raise ValueError("only parts is supported as a file layout setting")
        except (TypeError, ValueError, AttributeError) as error:
            raise DatagenBackendError(
                f"Benchmark 'tpcds_obt' supports only parts for data organization: {error}. "
                "Remove the data organization settings other than parts."
            ) from error
        return config.parts

    def _require_native_backend(self) -> None:
        bound = resolve_bound_backend(self)
        require_native_only_backend(
            "tpcds_obt",
            requested="legacy" if bound.name is not None and not bound.is_native else None,
            scale_factor=self.scale_factor,
        )

    def generate_data(
        self,
        tables: list[str] | None = None,
        output_format: str | None = None,
    ) -> dict[str, Any]:
        if tables is not None:
            logger.warning("TPC-DS-OBT ignores table selection and always emits a single OBT table.")

        parts = self._validate_source_layout()
        self._require_native_backend()
        self._resolve_default_output_dir()
        self.output_dir.mkdir(parents=True, exist_ok=True)

        obt_output_format = (output_format or self.output_format).lower()

        if not self.force_regenerate and self._existing_obt(obt_output_format, parts):
            self._effective_output_format = obt_output_format
            logger.info("Reusing existing OBT output in %s", self.output_dir)
            return self._generation_result()

        logger.info(
            "Generating %s with benchbox-datagen (scale factor %s) in %s...",
            OBT_TABLE_NAME,
            self.scale_factor,
            self.output_dir,
        )
        output_dir = Path(os.fspath(self.output_dir))
        owned = owned_table_paths(output_dir, read_source_manifest(output_dir))
        companion = f"{OBT_TABLE_NAME}_manifest.json"
        previous = owned.get(OBT_TABLE_NAME, set())
        listed = {OBT_TABLE_NAME: {*previous, companion} if previous else set()}
        expected = [f"{OBT_TABLE_NAME}.{obt_output_format}"] if parts == 1 else []
        with publishing_files(output_dir, listed, expected, companions=[companion]) as work:
            generation = write_native_obt(
                self.scale_factor,
                work,
                dimension_mode=self.dimension_mode.lower(),
                channels=[str(channel).lower() for channel in self.channels],
                table_format=obt_output_format,
                compression=self._parquet_codec(),
                parts=parts,
            )
            refuse_unlisted_files(output_dir, (file.path.name for file in generation.files), previous)
            retire_manifest(output_dir, owned)
        generation = replace(
            generation,
            files=[moved_file(file, output_dir) for file in generation.files],
            manifest=output_dir / generation.manifest.name,
        )
        remove_replaced_files(output_dir, OBT_TABLE_NAME, previous, [file.path for file in generation.files])
        self.manifest = generation.manifest
        self._enforce_coverage(generation.manifest)
        self._write_datagen_manifest(generation, obt_output_format, parts)
        self.tables[OBT_TABLE_NAME] = [file.path for file in generation.files]
        bound = resolve_bound_backend(self)
        self.datagen_binding = BoundDatagenBackend(
            NATIVE_BACKEND_NAME, generation.version, table_format=bound.table_format, parquet_codec=bound.parquet_codec
        )
        self._effective_output_format = obt_output_format
        return self._generation_result()

    def _generation_result(self) -> dict[str, Any]:
        return {"output_files": list(self.tables[OBT_TABLE_NAME]), "manifest": self.manifest}

    def _identity_hash(
        self,
        output_format: str,
        backend_version: str | None,
        parquet_writer: str | None = None,
        parquet_row_group_size: int | None = None,
        output_stamp: Mapping[str, Any] | None = None,
    ) -> str:
        return compute_obt_identity_hash(
            scale_factor=self.scale_factor,
            dimension_mode=self.dimension_mode,
            channels=self.channels,
            output_format=output_format,
            obt_schema_version=get_schema_version(),
            backend_version=backend_version,
            parquet_writer=parquet_writer,
            parquet_row_group_size=parquet_row_group_size,
            output_stamp=output_stamp,
        )

    def _write_datagen_manifest(self, generation: NativeObtGeneration, output_format: str, parts: int) -> None:
        from benchbox.utils.datagen_manifest import DataGenerationManifest

        is_parquet = output_format.lower() == "parquet"
        parquet_writer = read_parquet_writer(generation.files[0].path) if is_parquet else None
        identity_hash = self._identity_hash(
            output_format,
            generation.version,
            parquet_writer,
            PARQUET_ROW_GROUP_ROWS if is_parquet else None,
            generation.output_stamp or None,
        )
        extra_metadata: dict[str, Any] = {
            **generation.output_stamp,
            "dimension_mode": self.dimension_mode,
            "channels": list(self.channels),
            "output_format": output_format,
            "obt_schema_version": get_schema_version(),
            "data_generation_identity_hash": identity_hash,
        }
        if parts > 1:
            extra_metadata[_SOURCE_PARTS] = parts
        if is_parquet:
            extra_metadata["parquet_data_generation_identity_hash"] = identity_hash

        manifest = DataGenerationManifest(
            output_dir=self.output_dir,
            benchmark="tpcds_obt",
            scale_factor=self.scale_factor,
            formats=[output_format],
            generator_backend=NATIVE_BACKEND_NAME,
            generator_backend_version=generation.version,
            parquet_writer=parquet_writer,
            parquet_row_group_size=PARQUET_ROW_GROUP_ROWS if is_parquet else None,
            extra_metadata=extra_metadata,
        )
        for file in generation.files:
            manifest.add_entry(
                OBT_TABLE_NAME,
                file.path,
                row_count=file.rows,
                size_bytes=file.size_bytes,
                format=output_format,
                metadata={"compression": self._parquet_codec()} if is_parquet else None,
            )
        manifest.write()

    def _parquet_codec(self) -> str:
        return binding_plain_output(getattr(self, "datagen_binding", None))[1]

    def manifest_matches_datagen_identity(self, manifest: dict[str, Any]) -> bool:
        if str(manifest.get("dimension_mode", "")).lower() != self.dimension_mode.lower():
            return False
        recorded_channels = manifest.get("channels")
        if not isinstance(recorded_channels, list):
            return False
        if sorted(str(channel).lower() for channel in recorded_channels) != sorted(
            str(channel).lower() for channel in self.channels
        ):
            return False
        expected_format = self._effective_output_format or self.output_format
        if str(manifest.get("output_format", "")).lower() != expected_format.lower():
            return False
        return (
            self._matching_output_files(manifest, expected_format.lower(), self._validate_source_layout()) is not None
        )

    def _datagen_manifest_is_valid(self, manifest: dict[str, Any], output_format: str) -> bool:
        if str(manifest.get("benchmark", "")).lower() != "tpcds_obt":
            return False
        recorded_format = manifest.get("output_format")
        if isinstance(recorded_format, str) and recorded_format.lower() != output_format.lower():
            return False
        try:
            if float(manifest.get("scale_factor", -1)) != float(self.scale_factor):
                return False
        except (TypeError, ValueError):
            return False
        bound_backend = resolve_bound_backend(self)
        recorded_writer = manifest.get("parquet_writer")
        recorded_row_groups = manifest.get("parquet_row_group_size")
        if manifest.get("data_generation_identity_hash") != self._identity_hash(
            output_format,
            manifest.get("generator_backend_version"),
            recorded_writer,
            recorded_row_groups,
            recorded_output_stamp(manifest),
        ):
            return False
        if output_format.lower() == "parquet" and recorded_row_groups != PARQUET_ROW_GROUP_ROWS:
            return False
        from benchbox.utils.datagen_version import manifest_datagen_is_current

        return manifest_datagen_is_current(
            manifest,
            benchmark="tpcds_obt",
            expected_backend=bound_backend.name,
            expected_table_format=output_format,
        )

    def _manifest_matches_model(self, manifest: dict[str, Any]) -> bool:
        channels = manifest.get("channels")
        return (
            manifest.get("column_count") == len(get_obt_columns(self.dimension_mode))
            and str(manifest.get("mode", "")).lower() == self.dimension_mode.lower()
            and isinstance(channels, list)
            and sorted(str(channel) for channel in channels) == sorted(channel.lower() for channel in self.channels)
            and "coverage" in manifest
        )

    def _enforce_coverage(self, manifest_path: Path) -> None:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self._check_coverage(manifest_path, manifest.get("coverage"))

    def _check_coverage(self, manifest_path: Path, recorded: Any) -> None:
        coverage_spec = get_coverage()
        if not isinstance(recorded, dict):
            raise OBTCoverageError(f"{manifest_path} has no coverage record")
        enforced = (
            {str(channel).lower() for channel in self.channels} == set(SUPPORTED_CHANNELS)
            and self.dimension_mode.lower() == "full"
            and self.scale_factor >= 1.0
        )
        if bool(recorded.get("enforced")) != enforced:
            raise OBTCoverageError(
                f"{manifest_path} records coverage enforced={recorded.get('enforced')} but this build "
                f"requires enforced={enforced}"
            )
        missing_dates = int(recorded.get("missing_sold_dates") or 0)
        missing_items = int(recorded.get("missing_items") or 0) if coverage_spec.every_item_sold else 0
        if enforced and (missing_dates or missing_items):
            raise OBTCoverageError(
                f"{OBT_TABLE_NAME} breaks the coverage the TPC-DS OBT queries rely on: {missing_dates} calendar days "
                f"between {coverage_spec.sold_date_from} and {coverage_spec.sold_date_to} have no sale and "
                f"{missing_items} items never appear"
            )

    def _matching_output_files(
        self, datagen_manifest: dict[str, Any], output_format: str, parts: int
    ) -> list[Path] | None:
        requested = datagen_manifest.get(_SOURCE_PARTS, 1)
        if type(requested) is not int or requested != parts:
            return None
        companion = self.output_dir / f"{OBT_TABLE_NAME}_manifest.json"
        try:
            manifest = json.loads(companion.read_text(encoding="utf-8"))
            if not isinstance(manifest, dict) or not self._manifest_matches_model(manifest):
                logger.info("Existing OBT output at %s does not match the current OBT model.", self.output_dir)
                return None
            listed = manifest.get("output_files")
            tables = datagen_manifest["tables"]
            formats = tables[OBT_TABLE_NAME]["formats"]
            entries = formats[output_format]
            if (
                tables.keys() != {OBT_TABLE_NAME}
                or formats.keys() != {output_format}
                or not isinstance(listed, list)
                or not listed
                or not isinstance(entries, list)
                or len(entries) != len(listed)
            ):
                return None

            files: list[Path] = []
            plain = f"{OBT_TABLE_NAME}.{output_format}"
            codec = self._parquet_codec() if output_format == "parquet" else None
            total_rows = 0
            for index, (entry, native) in enumerate(zip(entries, listed, strict=True), 1):
                if not isinstance(entry, dict) or not isinstance(native, dict) or entry.get("is_directory"):
                    return None
                if codec is not None:
                    metadata = entry.get("metadata")
                    if not isinstance(metadata, dict) or metadata.get("compression") != codec:
                        return None
                name = native.get("file")
                numbered = f"{OBT_TABLE_NAME}.{index}.{output_format}" if parts > 1 else f"{plain}.{index}"
                if name != (plain if len(listed) == 1 else numbered):
                    return None
                size, rows = native.get("bytes"), native.get("rows")
                if (
                    entry.get("path") != name
                    or type(size) is not int
                    or size < 0
                    or entry.get("size_bytes") != size
                    or type(rows) is not int
                    or rows < 0
                    or entry.get("row_count") != rows
                ):
                    return None
                path = self.output_dir / name
                if path.is_symlink() or not path.is_file() or path.stat().st_size != size:
                    return None
                files.append(path)
                total_rows += rows
            if manifest.get("rows_total") != total_rows:
                return None
            self._check_coverage(companion, manifest.get("coverage"))
        except (KeyError, OSError, TypeError, ValueError, OBTCoverageError):
            return None
        return files

    def _existing_obt(self, output_format: str, parts: int = 1) -> bool:
        if generation_in_progress(self.output_dir):
            return False
        manifest = read_source_manifest(self.output_dir)
        if not self._datagen_manifest_is_valid(manifest, output_format):
            if output_format == "parquet" and (self.output_dir / f"{OBT_TABLE_NAME}.dat").exists():
                logger.info("Found stale .dat output. Regenerating as parquet.")
            elif output_format == "dat" and (self.output_dir / f"{OBT_TABLE_NAME}.parquet").exists():
                logger.info("Found existing .parquet output. Regenerating as dat.")
            return False
        files = self._matching_output_files(manifest, output_format, parts)
        if files is None:
            return False
        self.tables[OBT_TABLE_NAME] = files
        self.manifest = self.output_dir / f"{OBT_TABLE_NAME}_manifest.json"
        return True

    def get_query(
        self,
        query_id: Union[int, str],
        *,
        params: dict[str, Any] | None = None,
        seed: int | None = None,
        scale_factor: float | None = None,
        dialect: str | None = None,
        **kwargs: Any,
    ) -> str:
        sql = self.query_manager.get_query(
            query_id, params, seed=seed, scale_factor=scale_factor if scale_factor is not None else self.scale_factor
        )
        if dialect:
            sql = self.translate_query_text(sql, dialect, query_id=self._base_query_id(query_id))
        return sql

    def _base_query_id(self, query_id: Union[int, str]) -> int:
        return int(self.query_manager.split_variant(query_id)[0])

    def get_all_queries(self) -> dict[str, str]:
        return self.query_manager.get_statement_queries(scale_factor=self.scale_factor)

    def _rewrite_clickhouse_query(self, query_id: int, query_text: str) -> str:
        rewrite_names = _CLICKHOUSE_OBT_REWRITES.get(query_id)
        if rewrite_names is None:
            return query_text

        from benchbox.utils.dialect_utils import apply_rewrites

        schema = {
            OBT_TABLE_NAME: {column.name: column.data_type.value for column in get_obt_columns(self.dimension_mode)}
        }
        rewrites = [(name, {"schema": schema} if name == "decorrelate_subqueries" else {}) for name in rewrite_names]
        return apply_rewrites(query_text, "clickhouse", rewrites, keep_unchanged=False)

    @staticmethod
    def _translation_rewrites(target: str, query_id: int | None) -> list[tuple[str, dict[str, Any]]]:
        if target in _DERIVED_TABLE_ALIAS_DIALECTS:
            return [("add_derived_table_aliases", {})]
        from benchbox.utils.dialect_utils import UnknownSqlDialectError, resolve_sql_dialect

        try:
            resolved = resolve_sql_dialect(target)
        except UnknownSqlDialectError:
            return []
        rewrites: list[tuple[str, dict[str, Any]]] = []
        if resolved == "spark":
            if query_id in _SPARK_ALIAS_ORDER_QUERY_IDS:
                rewrites.append(("inline_order_by_aliases", {}))
            if query_id in _SPARK_IN_SUBQUERY_JOIN_QUERY_IDS:
                rewrites.append(("in_subquery_or_to_left_join", {}))
        if resolved == "postgres":
            if query_id in _POSTGRES_ALIAS_ORDER_QUERY_IDS:
                rewrites.append(("inline_order_by_aliases", {}))
            if query_id in _POSTGRES_ROUND_QUERY_IDS:
                rewrites.append(("round_inputs_to_decimal", {}))
        return rewrites

    def translate_query_text(self, query_text: str, target_dialect: str, *, query_id: int | None = None) -> str:
        target = target_dialect.lower()
        if target not in {"duckdb", "standard", "ansi"}:
            from benchbox.core.dataframe.schema_utils import schema_columns_for_target
            from benchbox.utils.dialect_utils import translate_sql_query

            translation_target = "clickhouse" if target == "clickhouse-local" else target
            query_text = translate_sql_query(
                query_text,
                target_dialect=translation_target,
                source_dialect="duckdb",
                identify=True,
                rewrites=self._translation_rewrites(target, query_id) or None,
                schema_columns=schema_columns_for_target(translation_target, lambda: self.get_schema()),
            )

        if target in {"clickhouse", "clickhouse-local"} and query_id is not None:
            query_text = self._rewrite_clickhouse_query(query_id, query_text)
        return query_text

    def get_queries(self, dialect: str | None = None) -> dict[str, str]:
        from benchbox.core.validation.stream_checks import current_query_generation

        generation = current_query_generation()
        queries = self.query_manager.get_statement_queries(
            scale_factor=self.scale_factor, seed=generation.seed if generation else None
        )
        if dialect:
            queries = {
                qid: self.translate_query_text(sql, dialect, query_id=self._base_query_id(qid))
                for qid, sql in queries.items()
            }
        return queries

    def supports_dataframe_mode(self) -> bool:
        return True

    def get_dataframe_queries(self) -> list[Any]:
        from benchbox.core.tpcds_obt.dataframe_queries import get_dataframe_queries

        return get_dataframe_queries()

    def get_dataframe_load_columns(self, table_name: str) -> list[str] | None:
        if table_name != OBT_TABLE_NAME:
            return None
        from benchbox.core.tpcds_obt.dataframe_queries import get_load_columns

        return get_load_columns()

    def execute_query(
        self,
        query_id: Union[int, str],
        connection: Any,
        params: Mapping[str, Any] | None = None,
    ) -> list[tuple[Any, ...]]:
        query = self.get_query(query_id)
        cursor = connection.cursor() if hasattr(connection, "cursor") else connection
        cursor.execute(query, params or {})
        return cursor.fetchall()

    def get_schema(self) -> dict[str, Any]:
        from benchbox.core.tpcds_obt import schema

        table = schema.get_obt_table(self.dimension_mode)
        return {table.name: table}

    def get_create_tables_sql(self, dialect: str = "standard", tuning_config=None) -> str:
        from benchbox.core.tpcds.schema import get_create_all_tables_sql
        from benchbox.core.tpcds_obt import schema
        from benchbox.utils.dialect_utils import translate_sql_query

        enable_primary_keys = tuning_config.primary_keys.enabled if tuning_config else False
        enable_foreign_keys = tuning_config.foreign_keys.enabled if tuning_config else False
        source_ddl = get_create_all_tables_sql(
            enable_primary_keys=enable_primary_keys,
            enable_foreign_keys=enable_foreign_keys,
        )
        source_ddl = re.sub(
            r"(?im)^CREATE TABLE (?!IF NOT EXISTS )",
            "CREATE TABLE IF NOT EXISTS ",
            source_ddl,
        )
        ddl = schema.get_obt_table(self.dimension_mode).get_create_table_sql()
        target = dialect.lower() if dialect else "duckdb"
        if target not in {"duckdb", "postgres", "ansi", "standard"}:
            source_statements = [stmt.strip() for stmt in source_ddl.split(";") if stmt.strip()]
            source_ddl = (
                ";\n\n".join(
                    translate_sql_query(
                        stmt,
                        target_dialect=target,
                        source_dialect="standard",
                        identify=True,
                        scope="schema_ddl",
                    )
                    for stmt in source_statements
                )
                + ";"
            )
            ddl = translate_sql_query(
                ddl, target_dialect=target, source_dialect="standard", identify=True, scope="schema_ddl"
            )
        return f"{source_ddl}\n\n{ddl}"

    def __enter__(self) -> TPCDSOBTBenchmark:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> bool:
        cleanup = getattr(self, "cleanup", None)
        if callable(cleanup):
            cleanup()
        return False


from benchbox.core.hooks.benchmark_hooks import (
    BenchmarkHookRegistry,
    BenchmarkOptionSpec,
    parse_str_list,
)

BenchmarkHookRegistry.register_option_specs(
    "tpcds_obt",
    BenchmarkOptionSpec(
        name="tpcds_source_dir",
        help="Removed: tpcds_obt no longer reads TPC-DS source files; use the output directory instead",
        aliases=("tpcds-source-dir",),
    ),
    BenchmarkOptionSpec(
        name="dimension_mode",
        default="full",
        help="OBT dimension mode",
        choices=("full", "minimal"),
        aliases=("dimension-mode",),
    ),
    BenchmarkOptionSpec(
        name="channels",
        parser=parse_str_list,
        help="Sales channels to include (store,web,catalog)",
    ),
    BenchmarkOptionSpec(
        name="output_format",
        default="parquet",
        help="Output format for OBT data",
        choices=("dat", "parquet"),
        aliases=("output-format",),
    ),
    BenchmarkOptionSpec(
        name="force_regenerate",
        parser=lambda v: v.strip().lower() in ("true", "1", "yes"),
        help="Force data regeneration",
        aliases=("force-regenerate",),
    ),
    benchmark_class=TPCDSOBTBenchmark,
)
