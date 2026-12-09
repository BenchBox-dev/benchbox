from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Union

from benchbox.base import BaseBenchmark
from benchbox.core.tpcds.compliance import validate_tpcds_scale
from benchbox.core.tpcds.constants import TPCDS_TABLE_NAMES
from benchbox.core.tpcds.generator import TPCDSDataGenerator
from benchbox.core.tpcds_obt.etl.transformer import SUPPORTED_CHANNELS, TPCDSOBTTransformer
from benchbox.core.tpcds_obt.queries import TPCDSOBTQueryManager
from benchbox.core.tpcds_obt.schema import OBT_TABLE_NAME, get_obt_columns
from benchbox.utils.cloud_storage import normalize_output_dir
from benchbox.utils.datagen_backend import DatagenBackendError, resolve_backend_output_dir, resolve_bound_backend
from benchbox.utils.generation_marker import generation_in_progress
from benchbox.utils.native_datagen import bind_default_datagen_backend, inherit_datagen_binding
from benchbox.utils.path_utils import get_benchmark_runs_datagen_path

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _SourceProvenance:
    loaded: bool = False
    backend: str | None = None
    backend_version: str | None = None
    binary_sha256: str | None = None
    identity: str | None = None


def _stripped(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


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


_ALTERNATE_FORMAT: dict[str, str] = {"parquet": "dat", "dat": "parquet"}


class TPCDSOBTBenchmark(BaseBenchmark):
    GENERATES_OWN_OUTPUT = True
    REQUIRED_LOADED_TABLES = ("tpcds_sales_returns_obt",)

    def __init__(
        self,
        scale_factor: float = 1.0,
        output_dir: Union[str, Path] | None = None,
        tpcds_source_dir: Union[str, Path] | None = None,
        parallel: int = 1,
        force_regenerate: bool = False,
        dimension_mode: str = "full",
        channels: list[str] | None = None,
        output_format: str = "parquet",
        **kwargs: Any,
    ) -> None:
        super().__init__(scale_factor=scale_factor, **kwargs)

        validate_tpcds_scale(scale_factor)

        self._name = "TPC-DS One Big Table Benchmark"
        self._version = "0.2"
        self._description = (
            "TPC-DS benchmark adapted to a single wide One Big Table with sales + returns merged across channels."
        )

        self._default_output_dir: str | None = None
        self.output_dir = normalize_output_dir(output_dir) if output_dir else None

        self._tpcds_source_dir: Any = normalize_output_dir(tpcds_source_dir) if tpcds_source_dir else None

        self.parallel = parallel
        self.force_regenerate = force_regenerate
        self.dimension_mode = dimension_mode
        self.channels = channels or list(SUPPORTED_CHANNELS)
        self.output_format = output_format
        self._data_organization_config = kwargs.get("data_organization")

        self._compression_kwargs = {
            k: v for k, v in kwargs.items() if k in ("compress_data", "compression_type", "compression_level")
        }

        self._data_generator: TPCDSDataGenerator | None = None
        self._obt_transformer: TPCDSOBTTransformer | None = None
        self._query_manager: TPCDSOBTQueryManager | None = None
        self.tables: dict[str, Path] = {}
        self.manifest: Path | None = None
        self._effective_output_format: str | None = None

        bind_default_datagen_backend(self, "tpcds_obt", compression=bool(self._compression_kwargs.get("compress_data")))
        self._resolve_default_output_dir()

    def _resolve_default_output_dir(self) -> None:
        if self.output_dir is not None and str(self.output_dir) != self._default_output_dir:
            return
        bound_backend = resolve_bound_backend(self)
        self.output_dir = resolve_backend_output_dir(
            get_benchmark_runs_datagen_path("tpcds_obt", self.scale_factor),
            "tpcds",
            backend=bound_backend.name,
            scale_factor=self.scale_factor,
            backend_version=bound_backend.version,
        )
        self._default_output_dir = str(self.output_dir)

    @property
    def tpcds_source_dir(self) -> Any:
        if self._tpcds_source_dir is not None:
            return self._tpcds_source_dir
        bound_backend = resolve_bound_backend(self)
        return resolve_backend_output_dir(
            get_benchmark_runs_datagen_path("tpcds", self.scale_factor),
            "tpcds",
            backend=bound_backend.name,
            scale_factor=self.scale_factor,
            backend_version=bound_backend.version,
        )

    @tpcds_source_dir.setter
    def tpcds_source_dir(self, value: Any) -> None:
        self._tpcds_source_dir = value

    @property
    def data_generator(self) -> TPCDSDataGenerator:
        if self._data_generator is None:
            self._data_generator = TPCDSDataGenerator(
                scale_factor=self.scale_factor,
                output_dir=self.tpcds_source_dir,
                parallel=self.parallel,
                force_regenerate=self.force_regenerate,
                data_organization=self._data_organization_config,
                **self._compression_kwargs,
            )
            inherit_datagen_binding(self._data_generator, self)
        return self._data_generator

    @property
    def obt_transformer(self) -> TPCDSOBTTransformer:
        if self._obt_transformer is None:
            self._obt_transformer = TPCDSOBTTransformer()
        return self._obt_transformer

    @property
    def query_manager(self) -> TPCDSOBTQueryManager:
        if self._query_manager is None:
            self._query_manager = inherit_datagen_binding(TPCDSOBTQueryManager(), self)
        return self._query_manager

    def get_data_source_benchmark(self) -> str:
        return "tpcds"

    def generate_data(
        self,
        tables: list[str] | None = None,
        output_format: str | None = None,
    ) -> dict[str, Any]:
        if tables is not None:
            logger.warning("TPC-DS-OBT ignores table selection and always emits a single OBT table.")

        self._resolve_default_output_dir()
        self.output_dir.mkdir(parents=True, exist_ok=True)

        obt_output_format = output_format or self.output_format
        source_refreshed = False
        source_layout_current = self._source_layout_is_current()
        if not self.force_regenerate and not source_layout_current:
            self.data_generator.generate()
            source_refreshed = True

        if not self.force_regenerate and self._existing_obt(obt_output_format):
            self._effective_output_format = obt_output_format
            logger.info("Reusing existing OBT output at %s", self.tables.get("tpcds_sales_returns_obt"))
            return {"table": self.tables.get("tpcds_sales_returns_obt"), "manifest": self.manifest}

        logger.info(
            "Generating base TPC-DS data (scale factor %s) in %s...",
            self.scale_factor,
            self.tpcds_source_dir,
        )
        if not source_refreshed:
            self.data_generator.generate()

        logger.info(
            "Transforming TPC-DS data from %s into OBT at %s...",
            self.tpcds_source_dir,
            self.output_dir,
        )
        result = self.obt_transformer.transform(
            tpcds_dir=self.tpcds_source_dir,
            output_dir=self.output_dir,
            mode=self.dimension_mode,
            channels=self.channels,
            output_format=obt_output_format,
            scale_factor=self.scale_factor,
        )

        self.tables["tpcds_sales_returns_obt"] = Path(result["table"])
        self.manifest = Path(result["manifest"])
        self._write_datagen_manifest(self.tables["tpcds_sales_returns_obt"], self.manifest, obt_output_format)
        self._effective_output_format = obt_output_format

        return result

    def _write_datagen_manifest(self, table_path: Path, obt_manifest_path: Path, output_format: str) -> None:
        from benchbox.utils.datagen_manifest import DataGenerationManifest
        from benchbox.utils.datagen_version import DUCKDB_COPY_PARQUET_WRITER, compute_datagen_identity_hash

        rows_total = 0
        try:
            obt_manifest = json.loads(obt_manifest_path.read_text(encoding="utf-8"))
            if isinstance(obt_manifest, dict):
                rows_total = int(obt_manifest.get("rows_total", 0) or 0)
        except (OSError, ValueError, TypeError):
            rows_total = 0

        source = self._source_provenance()
        is_parquet = output_format.lower() == "parquet"
        parquet_writer = DUCKDB_COPY_PARQUET_WRITER if is_parquet else None
        parquet_row_group_size = 122880 if is_parquet else None
        base_identity = self._current_source_identity(source)
        obt_identity_hash = compute_datagen_identity_hash(
            "tpcds_obt",
            configuration={
                "source_identity": base_identity,
                "dimension_mode": self.dimension_mode.lower(),
                "channels": sorted(str(channel).lower() for channel in self.channels),
                "output_format": output_format.lower(),
            },
            parquet_writer=parquet_writer,
            parquet_row_group_size=parquet_row_group_size,
            scale_factor=self.scale_factor,
        )
        extra_metadata: dict[str, Any] = {
            "dimension_mode": self.dimension_mode,
            "channels": list(self.channels),
            "output_format": output_format,
            "source_identity": base_identity,
            "data_generation_identity_hash": obt_identity_hash,
        }
        if is_parquet:
            extra_metadata["parquet_data_generation_identity_hash"] = obt_identity_hash
        if source.loaded:
            extra_metadata["generator_binary_sha256"] = source.binary_sha256

        manifest = DataGenerationManifest(
            output_dir=self.output_dir,
            benchmark="tpcds_obt",
            scale_factor=self.scale_factor,
            parallel=self.parallel,
            formats=[output_format],
            generator_backend=source.backend,
            generator_backend_version=source.backend_version,
            parquet_writer=parquet_writer,
            parquet_row_group_size=parquet_row_group_size,
            extra_metadata=extra_metadata,
        )
        manifest.add_entry(
            OBT_TABLE_NAME,
            table_path,
            row_count=rows_total,
            format=output_format,
        )
        manifest.write()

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
        obt_manifest_path = self.output_dir / "tpcds_sales_returns_obt_manifest.json"
        return (
            obt_manifest_path.exists()
            and self._manifest_matches_model(obt_manifest_path)
            and self._source_layout_is_current()
            and manifest.get("source_identity") == self._current_source_identity(self._source_provenance())
        )

    def _datagen_manifest_is_valid(self, output_format: str) -> bool:
        datagen_manifest_path = self.output_dir / "_datagen_manifest.json"
        if not datagen_manifest_path.exists():
            return False
        try:
            manifest = json.loads(datagen_manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        if not isinstance(manifest, dict):
            return False
        if str(manifest.get("benchmark", "")).lower() != "tpcds_obt":
            return False
        recorded_format = manifest.get("output_format")
        if isinstance(recorded_format, str) and recorded_format.lower() != output_format.lower():
            return False
        scale_factor = getattr(self, "scale_factor", None)
        if scale_factor is not None:
            try:
                if float(manifest.get("scale_factor", -1)) != float(scale_factor):
                    return False
            except (TypeError, ValueError):
                return False
        if manifest.get("source_identity") != self._current_source_identity(self._source_provenance()):
            return False
        from benchbox.utils.datagen_version import manifest_datagen_is_current

        bound_backend = resolve_bound_backend(self)
        return manifest_datagen_is_current(
            manifest,
            benchmark="tpcds_obt",
            expected_backend=bound_backend.name,
            expected_backend_version=bound_backend.version,
            expected_table_format=output_format,
        )

    def _source_manifest(self) -> dict[str, Any]:
        manifest_path = self.tpcds_source_dir / "_datagen_manifest.json"
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return manifest if isinstance(manifest, dict) else {}

    def _source_layout_is_current(self) -> bool:
        if not resolve_bound_backend(self).is_native:
            return True
        source = self._source_manifest()
        generator = self.data_generator
        if not isinstance(generator, TPCDSDataGenerator):
            return True
        config = generator._data_organization_config
        if config is not None and any(
            options.get(OBT_TABLE_NAME)
            for options in (config.table_configs, config.table_partition_configs, config.table_cluster_configs)
        ):
            raise DatagenBackendError(
                "Organization of the derived OBT output is not supported; configure its TPC-DS source tables."
            )
        return generator.manifest_matches_datagen_identity(source or {"tables": dict.fromkeys(TPCDS_TABLE_NAMES)})

    def _source_provenance(self) -> _SourceProvenance:
        manifest = self._source_manifest()
        if not manifest:
            return _SourceProvenance()
        backend = _stripped(manifest.get("generator_backend"))
        return _SourceProvenance(
            loaded=True,
            backend=backend.lower() if backend else None,
            backend_version=_stripped(manifest.get("generator_backend_version")),
            binary_sha256=_stripped(manifest.get("generator_binary_sha256")),
            identity=(
                None
                if manifest.get("data_organization")
                else _stripped(manifest.get("data_generation_identity_hash") or manifest.get("data_generation_hash"))
            ),
        )

    def _current_source_identity(self, source: _SourceProvenance) -> str:
        from benchbox.utils.datagen_version import compute_datagen_identity_hash

        if source.identity:
            return source.identity
        if source.loaded:
            backend, backend_version = source.backend, source.backend_version
        else:
            bound_backend = resolve_bound_backend(self)
            backend, backend_version = bound_backend.name, bound_backend.version
        return compute_datagen_identity_hash(
            "tpcds", backend=backend, backend_version=backend_version, scale_factor=self.scale_factor
        )

    def _manifest_matches_model(self, manifest_path: Path) -> bool:
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        if not isinstance(manifest, dict):
            return False
        return (
            manifest.get("column_count") == len(get_obt_columns(self.dimension_mode))
            and str(manifest.get("mode", "")).lower() == self.dimension_mode.lower()
            and sorted(manifest.get("channels") or []) == sorted(channel.lower() for channel in self.channels)
            and "coverage" in manifest
        )

    def _existing_obt(self, output_format: str) -> bool:
        if generation_in_progress(self.output_dir):
            return False
        existing_path = self.output_dir / f"tpcds_sales_returns_obt.{output_format}"
        manifest_path = self.output_dir / "tpcds_sales_returns_obt_manifest.json"
        if existing_path.exists() and manifest_path.exists():
            if not self._manifest_matches_model(manifest_path):
                logger.info(
                    "Existing OBT output at %s does not match the current OBT model (columns, mode, channels or "
                    "coverage record). Regenerating.",
                    existing_path,
                )
                return False
            if not self._datagen_manifest_is_valid(output_format):
                logger.info(
                    "Existing OBT output at %s is missing a current _datagen_manifest.json. Regenerating.",
                    existing_path,
                )
                return False
            self.tables["tpcds_sales_returns_obt"] = existing_path
            self.manifest = manifest_path
            return True
        other_format = _ALTERNATE_FORMAT.get(output_format)
        if other_format is None:
            return False
        other_path = self.output_dir / f"tpcds_sales_returns_obt.{other_format}"
        if other_path.exists():
            if output_format == "parquet":
                logger.info(
                    "Found stale .dat output at %s. Regenerating as parquet. "
                    "Delete the .dat manually to reclaim disk space.",
                    other_path,
                )
            else:
                logger.info(
                    "Found existing .parquet output at %s. Regenerating as dat "
                    "because --benchmark-option output_format=dat was specified.",
                    other_path,
                )
        return False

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
        queries = self.query_manager.get_statement_queries(scale_factor=self.scale_factor)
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
        help="Directory containing TPC-DS source data",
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
