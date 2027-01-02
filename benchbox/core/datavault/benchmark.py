# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

import logging
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional, Union

from benchbox.base import BaseBenchmark
from benchbox.core.query_catalog_base import TranslatableQueryMixin

if TYPE_CHECKING:
    from cloudpathlib import CloudPath

    from benchbox.utils.cloud_storage import DatabricksPath

PathLike = Union[Path, "CloudPath", "DatabricksPath"]

from benchbox.core.datavault.schema import (
    TABLES,
    TABLES_BY_NAME,
    get_create_all_tables_sql,
    get_table_loading_order,
)
from benchbox.utils.cloud_storage import normalize_output_dir
from benchbox.utils.datagen_backend import resolve_backend_output_dir, resolve_bound_backend
from benchbox.utils.datagen_manifest import read_source_manifest
from benchbox.utils.generation_marker import generation_in_progress
from benchbox.utils.native_datagen import (
    bind_default_datagen_backend,
    binding_plain_output,
    data_organization_in_effect,
    inherit_datagen_binding,
    manifest_matches_plain_output,
    release_parquet_dataset,
)
from benchbox.utils.path_utils import (
    DATASET_FORMAT_MARKER,
    dataset_format_path,
    get_benchmark_runs_datagen_path,
)
from benchbox.utils.scale_factor import format_scale_factor

logger = logging.getLogger(__name__)


class DataVaultBenchmark(TranslatableQueryMixin, BaseBenchmark):
    SUPPORTED_HASH_ALGORITHMS = ("md5", "sha256")

    _source_dialect = "duckdb"
    _native_source_passthrough = True

    def __init__(
        self,
        scale_factor: float = 1.0,
        output_dir: Optional[Union[str, Path]] = None,
        parallel: int = 1,
        force_regenerate: bool = False,
        hash_algorithm: str = "md5",
        record_source: str = "TPCH",
        seed: Optional[int] = None,
        compress_data: bool = False,
        **kwargs: Any,
    ) -> None:
        if hash_algorithm not in self.SUPPORTED_HASH_ALGORITHMS:
            raise ValueError(
                f"Unsupported hash algorithm: '{hash_algorithm}'. "
                f"Supported algorithms: {self.SUPPORTED_HASH_ALGORITHMS}."
            )

        compression_type: str = kwargs.pop("compression_type", "none")
        compression_level: Optional[int] = kwargs.pop("compression_level", None)
        self._data_organization_config = kwargs.get("data_organization")
        super().__init__(scale_factor=scale_factor, output_dir=output_dir, **kwargs)

        self._name = "Data Vault Benchmark"
        self._version = "1.0"
        self._description = (
            "Data Vault 2.0 benchmark based on TPC-H source data. "
            "Transforms 8 TPC-H tables into 21 Data Vault tables (7 Hubs, 6 Links, 8 Satellites)."
        )

        self.parallel = parallel
        self.force_regenerate = force_regenerate
        self.seed = seed
        self.hash_algorithm = hash_algorithm
        self.record_source = record_source

        self.compress_data = compress_data
        self.compression_type = compression_type
        self.compression_level = compression_level

        if output_dir is not None:
            self.output_dir = normalize_output_dir(output_dir)
        elif not hasattr(self, "output_dir") or self.output_dir is None:
            self.output_dir = get_benchmark_runs_datagen_path(self._get_benchmark_name(), self.scale_factor)

        self._tpch_generator: Optional[Any] = None
        self._etl_transformer: Optional[Any] = None
        self._query_manager: Optional[Any] = None

        self._tpch_source_dir: Optional[PathLike] = None

        bind_default_datagen_backend(self, "datavault")

    @property
    def output_dir(self) -> Any:
        return BaseBenchmark.output_dir.fget(self)

    @output_dir.setter
    def output_dir(self, value: Optional[Union[str, Path]]) -> None:
        BaseBenchmark.output_dir.fset(self, value)
        self._tpch_source_dir = None
        generator = self.__dict__.get("_tpch_generator")
        if generator is not None:
            generator.output_dir = self.tpch_source_dir

    @property
    def tpch_source_dir(self) -> PathLike:
        if self._tpch_source_dir is None:
            sf_str = format_scale_factor(self.scale_factor)
            if self.output_dir is not None:
                parent = self.output_dir.parent
            else:
                parent = Path.cwd() / "benchmark_runs" / "datagen"
            bound_backend = resolve_bound_backend(self)
            source_dir = resolve_backend_output_dir(
                parent / f"tpch_{sf_str}",
                "tpch",
                backend=bound_backend.name,
                scale_factor=self.scale_factor,
            )
            own_name = self.output_dir.name if self.output_dir is not None else ""
            self._tpch_source_dir = dataset_format_path(source_dir, own_name.partition(DATASET_FORMAT_MARKER)[2])
        result = self._tpch_source_dir
        assert result is not None
        return result

    def _validate_source_layout(self) -> None:
        self.tpch_generator.validate_native_organization()

    @property
    def tpch_generator(self) -> Any:
        if self._tpch_generator is None:
            from benchbox.core.tpch.generator import TPCHDataGenerator

            self._tpch_generator = TPCHDataGenerator(
                scale_factor=self.scale_factor,
                output_dir=self.tpch_source_dir,
                parallel=self.parallel,
                force_regenerate=self.force_regenerate,
                compress_data=self.compress_data,
                compression_type=self.compression_type,
                compression_level=self.compression_level,
                data_organization=self._data_organization_config,
            )
            inherit_datagen_binding(self._tpch_generator, self)
        return self._tpch_generator

    @property
    def etl_transformer(self) -> Any:
        if self._etl_transformer is None:
            from benchbox.core.datavault.etl.transformer import DataVaultETLTransformer

            self._etl_transformer = DataVaultETLTransformer(
                scale_factor=self.scale_factor,
                hash_algorithm=self.hash_algorithm,
                record_source=self.record_source,
                compress_data=self.compress_data,
                compression_type=self.compression_type,
                compression_level=self.compression_level,
            )
        return self._etl_transformer

    @property
    def query_manager(self) -> Any:
        if self._query_manager is None:
            from benchbox.core.datavault.queries import DataVaultQueryManager

            self._query_manager = inherit_datagen_binding(
                DataVaultQueryManager(seed=self.seed, scale_factor=self.scale_factor), self
            )
        return self._query_manager

    def _source_layout_is_current(self, source: dict[str, Any]) -> bool:
        from benchbox.core.tpch.schema import TABLES as TPCH_TABLES

        return not generation_in_progress(
            self.tpch_source_dir
        ) and self.tpch_generator.manifest_matches_datagen_identity(
            source or {"tables": dict.fromkeys(table.name.lower() for table in TPCH_TABLES)}
        )

    def manifest_matches_datagen_identity(self, manifest: dict[str, Any]) -> bool:
        from benchbox.core.datavault.etl.transformer import datavault_source_provenance

        if not resolve_bound_backend(self).is_native:
            return not data_organization_in_effect(self.tpch_generator)
        source = read_source_manifest(self.tpch_source_dir)
        return (
            source.get("benchmark") == "tpch"
            and self._source_layout_is_current(source)
            and manifest.get("source_provenance") == datavault_source_provenance(source)
            and manifest_matches_plain_output(manifest, *binding_plain_output(getattr(self, "datagen_binding", None)))
        )

    def _check_existing_manifest(self) -> Optional[dict[str, Path]]:
        if generation_in_progress(self.output_dir):
            return None
        from benchbox.utils.datagen_manifest import (
            MANIFEST_FILENAME,
            get_table_files,
            load_manifest,
            manifest_matches_compression,
            resolve_compression_metadata,
        )

        manifest_path = self.output_dir / MANIFEST_FILENAME
        if not manifest_path.exists():
            return None

        try:
            manifest = load_manifest(manifest_path)

            if manifest.get("benchmark", "").lower() != "datavault":
                logger.debug("Manifest benchmark mismatch, regenerating")
                return None

            if float(manifest.get("scale_factor", 0)) != float(self.scale_factor):
                logger.debug("Manifest scale factor mismatch, regenerating")
                return None

            from benchbox.utils.datagen_version import manifest_datagen_is_current

            bound_backend = resolve_bound_backend(self)
            parquet = binding_plain_output(getattr(self, "datagen_binding", None))[0] == "parquet"
            compression = resolve_compression_metadata(None if parquet else self.etl_transformer)
            if not manifest_matches_compression(manifest, compression):
                return None
            if not manifest_datagen_is_current(
                manifest,
                benchmark="datavault",
                expected_backend=bound_backend.name,
            ):
                logger.debug("Manifest datagen provenance is missing or stale, regenerating")
                return None

            if not self.manifest_matches_datagen_identity(manifest):
                return None

            tables = manifest.get("tables", {})
            file_paths: dict[str, Path] = {}

            for table_name in tables:
                entries = get_table_files(manifest, table_name)
                if entries:
                    rel_path = entries[0].get("path", "")
                    full_path = self.output_dir / rel_path
                    if full_path.exists():
                        file_paths[table_name] = full_path
                    else:
                        logger.debug(f"File {full_path} from manifest does not exist")
                        return None

            if len(file_paths) < 21:
                logger.debug(f"Only found {len(file_paths)} tables in manifest, expected 21")
                return None

            return file_paths

        except Exception as e:
            logger.debug(f"Error reading manifest: {e}")
            return None

    def generate_data(
        self,
        tables: Optional[list[str]] = None,
        output_format: str = "tbl",
    ) -> dict[str, Any]:
        if self.output_dir is None:
            raise ValueError("output_dir must be set before generating data")

        self.output_dir.mkdir(parents=True, exist_ok=True)

        source_refreshed = False
        if not self.force_regenerate and resolve_bound_backend(self).is_native:
            source = read_source_manifest(self.tpch_source_dir)
            if not self._source_layout_is_current(source):
                release_parquet_dataset(self.tpch_generator, self.tpch_source_dir)
                self.tpch_generator.generate()
                source_refreshed = True

        if not self.force_regenerate:
            existing_files = self._check_existing_manifest()
            if existing_files:
                logger.info(
                    f"Valid Data Vault data found at scale factor {self.scale_factor} "
                    f"({len(existing_files)} tables). Skipping regeneration."
                )
                self.tables = existing_files
                return existing_files

        if self.force_regenerate:
            logger.info("Force regeneration requested")

        logger.info(f"Generating Data Vault data at scale factor {self.scale_factor}")

        logger.info("Step 1/2: Generating TPC-H source data...")
        logger.info(f"  TPC-H source directory: {self.tpch_source_dir}")
        if not source_refreshed:
            release_parquet_dataset(self.tpch_generator, self.tpch_source_dir)
            tpch_files = self.tpch_generator.generate()
            logger.info(f"Generated {len(tpch_files)} TPC-H source files")

        logger.info("Step 2/2: Transforming to Data Vault format...")
        table_format, parquet_codec = binding_plain_output(getattr(self, "datagen_binding", None))
        dv_files = self.etl_transformer.transform(
            tpch_dir=self.tpch_source_dir,
            output_dir=self.output_dir,
            tables=tables,
            output_format="parquet" if table_format == "parquet" else output_format,
            parquet_codec=parquet_codec,
        )
        logger.info(f"Generated {len(dv_files)} Data Vault tables")

        self.tables = dv_files
        return dv_files

    def get_query(
        self,
        query_id: Union[int, str],
        dialect: Optional[str] = None,
        *,
        params: Optional[dict[str, Any]] = None,
    ) -> str:
        if params is not None:
            raise ValueError("Data Vault queries are static and don't accept parameters")
        return self.translate_for_dialect(self.query_manager.get_query(query_id), dialect)

    def get_all_queries(self) -> dict[str, str]:
        return self.query_manager.get_all_queries()

    def get_queries(self, dialect: Optional[str] = None) -> dict[str, str]:
        return {str(k): self.translate_for_dialect(v, dialect) for k, v in self.query_manager.get_all_queries().items()}

    def execute_query(
        self,
        query_id: Union[int, str],
        connection: Any,
        params: Optional[Mapping[str, Any]] = None,
    ) -> list[tuple[Any, ...]]:
        query = self.get_query(query_id)
        cursor = connection.cursor() if hasattr(connection, "cursor") else connection
        cursor.execute(query)
        return cursor.fetchall()

    def get_schema(self) -> dict[str, Any]:
        return TABLES_BY_NAME.copy()

    def get_create_tables_sql(
        self,
        dialect: str = "duckdb",
        tuning_config: Optional[Any] = None,
    ) -> str:
        from benchbox.utils.dialect_utils import translate_sql_query

        enable_pk = True
        enable_fk = True

        if tuning_config is not None:
            enable_pk = getattr(tuning_config.primary_keys, "enabled", True)
            enable_fk = getattr(tuning_config.foreign_keys, "enabled", True)

        ddl = get_create_all_tables_sql(
            enable_primary_keys=enable_pk,
            enable_foreign_keys=enable_fk,
        )

        target = dialect.lower() if dialect else "duckdb"
        if target not in {"duckdb", "postgres", "ansi", "standard"}:
            statements = [stmt.strip() for stmt in ddl.split(";\n") if stmt.strip()]
            translated = [
                translate_sql_query(
                    stmt,
                    target_dialect=target,
                    source_dialect="standard",
                    identify=True,
                    scope="schema_ddl",
                )
                for stmt in statements
            ]
            ddl = ";\n\n".join(translated) + ";"

        return ddl

    def get_table_loading_order(self, available_tables: Optional[list[str]] = None) -> list[str]:
        full_order = get_table_loading_order()
        if available_tables is None:
            return full_order
        available_set = set(available_tables)
        return [t for t in full_order if t in available_set]

    def get_table_count(self) -> int:
        return len(TABLES)

    def supports_dataframe_mode(self) -> bool:
        return True

    def get_dataframe_queries(self) -> list[Any]:
        from benchbox.core.datavault.dataframe_queries import DATAVAULT_DATAFRAME_QUERIES

        return DATAVAULT_DATAFRAME_QUERIES.get_all_queries()

    def _get_benchmark_name(self) -> str:
        return "datavault"

    def cleanup(self) -> None:
        if self._tpch_generator is not None and hasattr(self._tpch_generator, "cleanup"):
            self._tpch_generator.cleanup()
        super().cleanup()

    def __enter__(self) -> "DataVaultBenchmark":
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> bool:
        self.cleanup()
        return False


from benchbox.core.hooks.benchmark_hooks import (
    BenchmarkHookRegistry,
    BenchmarkOptionSpec,
    parse_int,
)

BenchmarkHookRegistry.register_option_specs(
    "datavault",
    BenchmarkOptionSpec(
        name="hash_algorithm",
        default="md5",
        help="Hash algorithm for hub/link keys",
        choices=DataVaultBenchmark.SUPPORTED_HASH_ALGORITHMS,
        aliases=("hash-algorithm",),
    ),
    BenchmarkOptionSpec(
        name="record_source",
        default="TPCH",
        help="Record source identifier for audit columns",
        aliases=("record-source",),
    ),
    BenchmarkOptionSpec(
        name="seed",
        parser=parse_int,
        help="Random seed for query parameter generation",
    ),
    BenchmarkOptionSpec(
        name="force_regenerate",
        parser=lambda v: v.strip().lower() in ("true", "1", "yes"),
        help="Force data regeneration",
        aliases=("force-regenerate",),
    ),
    benchmark_class=DataVaultBenchmark,
)
