# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

import csv
import importlib
import logging
from collections.abc import Mapping
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Union

from benchbox.base import BaseBenchmark, GeneratorOutputDirMixin
from benchbox.core.benchmark_mixins import load_planned_table, open_delimited, plan_table_loads
from benchbox.core.library_synthetic import (
    LibrarySyntheticSource,
    flatten_table_paths,
    library_synthetic_provenance,
    settle_source_binding,
)
from benchbox.core.nyctaxi.downloader import (
    PINNED_SOURCE_MONTHS,
    PINNED_SOURCE_YEAR,
    FHVDataDownloader,
    GreenTaxiDataDownloader,
    HVFHVDataDownloader,
    NYCTaxiDataDownloader,
    TripSourceUnavailable,
)
from benchbox.core.nyctaxi.queries import NYCTaxiQueryManager
from benchbox.core.nyctaxi.schema import (
    NYC_TAXI_SCHEMA,
    TaxiType,
    get_create_tables_sql,
)
from benchbox.core.query_catalog_base import TranslatableQueryMixin
from benchbox.utils.compression import DEFAULT_OUTPUT_COMPRESSION_TYPE
from benchbox.utils.compression_mixin import extract_compression_kwargs
from benchbox.utils.datagen_backend import NATIVE_BACKEND_NAME, resolve_bound_backend
from benchbox.utils.datagen_manifest import (
    DataGenerationManifest,
    file_sha256,
    read_source_manifest,
    resolve_compression_metadata,
)
from benchbox.utils.datagen_version import PARQUET_WRITER, native_parquet_identity
from benchbox.utils.native_datagen import (
    DELIMITED_FORMATS,
    load_benchbox_datagen,
    manifest_matches_plain_output,
)
from benchbox.utils.organized_publication import owned_table_paths, record_replaceable_files, refuse_unlisted_files
from benchbox.utils.path_utils import get_benchmark_runs_datagen_path

if TYPE_CHECKING:
    from benchbox.core.connection import DatabaseConnection


class NYCTaxiBenchmark(GeneratorOutputDirMixin, TranslatableQueryMixin, BaseBenchmark):
    _source_dialect = "duckdb"
    _native_source_passthrough = True

    AVAILABLE_YEARS = list(range(2019, 2026))

    OUTPUT_DIR_GENERATOR_ATTRS = ("downloader", "green_downloader", "hvfhv_downloader", "fhv_downloader")

    def __init__(
        self,
        scale_factor: float = 1.0,
        output_dir: Union[str, Path] | None = None,
        year: int = 2019,
        months: list[int] | None = None,
        seed: int | None = None,
        verbose: int | bool = 0,
        force_regenerate: bool = False,
        taxi_types: list[TaxiType] | None = None,
        allow_synthetic_fallback: bool = False,
        **kwargs: Any,
    ) -> None:
        quiet = kwargs.pop("quiet", False)
        if year not in self.AVAILABLE_YEARS:
            raise ValueError(f"year must be in {self.AVAILABLE_YEARS[0]}-{self.AVAILABLE_YEARS[-1]}, got {year}")

        resolved_output_dir = (
            Path(output_dir) if output_dir else get_benchmark_runs_datagen_path("nyctaxi", scale_factor)
        )
        super().__init__(
            scale_factor=scale_factor,
            output_dir=resolved_output_dir,
            verbose=verbose,
            quiet=quiet,
            force_regenerate=force_regenerate,
            **kwargs,
        )

        self.year = year
        self.months = months
        self.seed = seed
        self.force_regenerate = force_regenerate
        self.taxi_types: list[TaxiType] = taxi_types if taxi_types is not None else [TaxiType.YELLOW]

        self.csv_has_header: bool = True

        self._name = "NYC Taxi OLAP"
        self._version = "1.0"
        self._description = "NYC Taxi & Limousine Commission trip data for OLAP analytics"

        self.logger = logging.getLogger("benchbox.core.nyctaxi.benchmark")
        compression_kwargs = extract_compression_kwargs(kwargs)

        downloader_options = {
            "scale_factor": scale_factor,
            "output_dir": self.output_dir,
            "year": year,
            "months": months,
            "seed": seed,
            "verbose": verbose,
            "quiet": quiet,
            "force_redownload": force_regenerate,
            **compression_kwargs,
        }
        self.downloader = NYCTaxiDataDownloader(**downloader_options)

        self.green_downloader: GreenTaxiDataDownloader | None = None
        self.hvfhv_downloader: HVFHVDataDownloader | None = None
        self.fhv_downloader: FHVDataDownloader | None = None

        if TaxiType.GREEN in self.taxi_types:
            self.green_downloader = GreenTaxiDataDownloader(**downloader_options)
        if TaxiType.HVFHV in self.taxi_types:
            self.hvfhv_downloader = HVFHVDataDownloader(**downloader_options)
        if TaxiType.FHV in self.taxi_types:
            self.fhv_downloader = FHVDataDownloader(**downloader_options)

        if months:
            start_month = min(months)
            end_month = max(months)
        else:
            start_month = 1
            end_month = 12

        import calendar

        start_date = datetime(year, start_month, 1)
        _, last_day = calendar.monthrange(year, end_month)
        end_date = datetime(year, end_month, last_day)

        self.query_manager = NYCTaxiQueryManager(
            start_date=start_date,
            end_date=end_date,
            seed=seed,
            include_green_queries=TaxiType.GREEN in self.taxi_types,
            include_hvfhv_queries=TaxiType.HVFHV in self.taxi_types,
            include_fhv_queries=TaxiType.FHV in self.taxi_types,
            include_cross_type_queries=(TaxiType.GREEN in self.taxi_types and TaxiType.HVFHV in self.taxi_types),
        )

        self.tables: dict[str, Path | list[Path]] = {}
        self.allow_synthetic_fallback = allow_synthetic_fallback
        self._compression_kwargs = compression_kwargs
        self._data_organization = kwargs.get("data_organization")
        self._synthetic_stats: dict[str, Any] | None = None

    def generate_data(self) -> list[Union[str, Path]]:
        self.log_verbose(
            f"Generating NYC Taxi data (SF={self.scale_factor}, types={[t.value for t in self.taxi_types]})"
        )

        self._synthetic_stats = None
        for downloader in (self.downloader, self.green_downloader, self.hvfhv_downloader, self.fhv_downloader):
            if downloader is not None:
                downloader.parquet_codec = self._requested_parquet_codec()
        self._previous_csv_variants = self._verify_previous_csv_variants()
        try:
            self.tables = self._download_tables()
        except TripSourceUnavailable:
            if not self.allow_synthetic_fallback:
                raise
            self.tables = self._generate_synthetic_tables()
            settle_source_binding(self, synthetic=True)
            return flatten_table_paths(self.tables)

        settle_source_binding(self, synthetic=False)
        if self.verbose_enabled:
            stats = self.downloader.get_download_stats()
            self.logger.info(f"Data ready: year={stats['year']}, sample_rate={stats['sample_rate']:.4f}")
        self._write_manifest()
        return flatten_table_paths(self.tables)

    def _requested_parquet_codec(self) -> str | None:
        bound = resolve_bound_backend(self)
        if bound.table_format != "parquet":
            return None
        return bound.parquet_codec or DEFAULT_OUTPUT_COMPRESSION_TYPE

    def _download_tables(self) -> dict[str, Path]:
        tables = self.downloader.download()

        if self.green_downloader is not None:
            self.log_verbose("Downloading Green Taxi data...")
            tables["green_trips"] = self.green_downloader.download()

        if self.hvfhv_downloader is not None:
            self.log_verbose("Downloading HVFHV data...")
            tables["hvfhv_trips"] = self.hvfhv_downloader.download()

        if self.fhv_downloader is not None:
            self.log_verbose("Downloading FHV data...")
            tables["fhv_trips"] = self.fhv_downloader.download()

        return tables

    def _validate_source_layout(self) -> None:
        if self.allow_synthetic_fallback:
            self._synthetic_source().validate_native_organization(tables=self._get_active_tables())

    def _synthetic_source(self) -> LibrarySyntheticSource:
        return LibrarySyntheticSource.for_benchmark(self, "nyctaxi", "NYC Taxi", NYC_TAXI_SCHEMA)

    def _generate_synthetic_tables(self) -> dict[str, Path | list[Path]]:
        if self.year != PINNED_SOURCE_YEAR or (self.months and sorted(self.months) != PINNED_SOURCE_MONTHS):
            raise ValueError(
                "allow_synthetic_fallback generates calendar year "
                f"{PINNED_SOURCE_YEAR} with every month through benchbox-datagen; "
                f"got year={self.year}, months={self.months}"
            )
        self.log_verbose("TLC download failed; generating synthetic NYC Taxi data with benchbox-datagen")
        source = self._synthetic_source()
        active = self._get_active_tables()
        downloads = {
            table: self.output_dir / self.downloader.get_compressed_filename(f"{table}.csv") for table in active
        }
        earlier = self._record_earlier_downloads(downloads)
        provenance = library_synthetic_provenance()
        pending = {}

        def record_replacements(moves: Mapping[str, Path]) -> None:
            for name, staged in moves.items():
                table, _, suffix = name.partition(".")
                if (
                    table == "taxi_zones"
                    or table not in downloads
                    or (suffix != "csv" and not suffix.startswith("csv."))
                ):
                    continue
                path = self.output_dir / name
                self.downloader.check_contract_sidecar(path)
                pending[path] = self.downloader.record_pending_download(path, staged, file_sha256(staged))

        tables = source.generate(
            self.output_dir,
            active,
            extra_metadata={
                "source_provenance": {table: provenance for table in active if table != "taxi_zones"},
            },
            before_publish=record_replacements,
            before_unlink=self._verify_retired_csv_variant,
        )
        written = {path for value in tables.values() for path in (value if isinstance(value, list) else [value])}
        for path, digest in earlier.items():
            if path in written or not path.exists():
                self.downloader.discard_replaced_contract(path, digest)
        for path, receipt in pending.items():
            self.downloader.clear_pending_download(path, receipt)
        row_counts = load_benchbox_datagen().row_counts("nyctaxi", float(self.scale_factor))
        self._synthetic_stats = {
            "source": "synthetic",
            "scale_factor": self.scale_factor,
            "sample_rate": self.downloader.sample_rate,
            "year": self.year,
            "months": self.months,
            "seed": self.seed,
            "row_counts": {table: row_counts[table] for table in active},
            "source_provenance": provenance,
        }
        return tables

    def _listed_download_variants(self, table: str, listed: set[str]) -> set[str]:
        parquet = f"{table}.parquet"
        return {
            name
            for name in listed
            if name == f"{table}.csv"
            or name.startswith(f"{table}.csv.")
            or (name == parquet and self.downloader._contract_sidecar_path(self.output_dir / name).exists())
        }

    def _verify_previous_csv_variants(self) -> dict[Path, tuple[list[int], str]]:
        manifest = read_source_manifest(self.output_dir)
        owned = owned_table_paths(self.output_dir, manifest)
        verified = {}
        for table in self._get_active_tables():
            current = self.downloader.output_filename(f"{table}.csv")
            for name in self._listed_download_variants(table, owned.get(table, set())) - {current}:
                candidate = self.output_dir / name
                if not candidate.exists():
                    refuse_unlisted_files(self.output_dir, [name], ())
                    continue
                identity = self.downloader._file_identity(candidate)
                digest = self.downloader.verified_output_digest(candidate, manifest)
                if not digest or identity != self.downloader._file_identity(candidate):
                    refuse_unlisted_files(self.output_dir, [name], ())
                else:
                    verified[candidate] = (identity, digest)
        return verified

    def _verify_retired_csv_variant(self, path: Path) -> None:
        table = path.name.partition(".")[0]
        if path.name != self.downloader.output_filename(f"{table}.csv"):
            self.verify_replaced_file(path)

    def verify_replaced_file(self, path: Path) -> None:
        table = path.name.partition(".")[0]
        if path.parent != self.output_dir or not self._listed_download_variants(table, {path.name}):
            return
        evidence = self._previous_csv_variants.get(path)
        if evidence is None:
            refuse_unlisted_files(path.parent, [path.name], ())
            return
        identity, digest = evidence
        if (
            self.downloader._file_identity(path) != identity
            or file_sha256(path) != digest
            or self.downloader._file_identity(path) != identity
        ):
            refuse_unlisted_files(path.parent, [path.name], ())
        self.downloader._contract_sidecar_path(path).unlink(missing_ok=True)

    def _record_earlier_downloads(self, downloads: dict[str, Path]) -> dict[Path, str]:
        manifest = read_source_manifest(self.output_dir)
        owned = owned_table_paths(self.output_dir, manifest)
        earlier = {}
        for table, path in downloads.items():
            if table == "taxi_zones":
                continue
            listed = owned.get(table, set())
            names = self._listed_download_variants(table, listed)
            names.add(path.name)
            for name in names:
                candidate = path.with_name(name)
                self.downloader.check_contract_sidecar(candidate)
                self.downloader.check_pending_download(candidate)
                if digest := self.downloader.verified_output_digest(candidate, manifest):
                    owned.setdefault(table, set()).add(name)
                    earlier[candidate] = digest
                elif name in listed:
                    refuse_unlisted_files(self.output_dir, [name], ())
        if earlier:
            record_replaceable_files(self.output_dir, owned)
            for path, digest in earlier.items():
                self.downloader.invalidate_contract_sidecar(path, digest)
        return earlier

    def _write_manifest(self) -> None:
        if not self.tables:
            return

        yellow_stats = self.downloader.get_download_stats()
        row_counts = dict(yellow_stats.get("row_counts", {}))

        if self.green_downloader is not None:
            row_counts.update(self.green_downloader.get_download_stats().get("row_counts", {}))

        if self.hvfhv_downloader is not None:
            row_counts.update(self.hvfhv_downloader.get_download_stats().get("row_counts", {}))

        if self.fhv_downloader is not None:
            row_counts.update(self.fhv_downloader.get_download_stats().get("row_counts", {}))

        codec = self.downloader.parquet_codec
        parquet_stamp: dict[str, Any] = {}
        parquet_metadata: dict[str, str] = {}
        if codec:
            from benchbox.utils.format_converters.base import DEFAULT_ROW_GROUP_SIZE

            parquet_stamp = {
                "formats": ["parquet"],
                "parquet_writer": PARQUET_WRITER,
                "parquet_row_group_size": DEFAULT_ROW_GROUP_SIZE,
            }
            parquet_metadata = {
                "parquet_compression": codec,
                "parquet_data_generation_identity_hash": native_parquet_identity(
                    {"benchmark": "nyctaxi", "scale_factor": float(self.scale_factor)},
                    parquet_writer=PARQUET_WRITER,
                    parquet_row_group_size=DEFAULT_ROW_GROUP_SIZE,
                    table_layouts=None,
                ),
            }

        manifest = DataGenerationManifest(
            output_dir=self.output_dir,
            benchmark="nyctaxi",
            scale_factor=self.scale_factor,
            compression=resolve_compression_metadata(self.downloader),
            parallel=1,
            seed=self.seed,
            **parquet_stamp,
            extra_metadata={
                **parquet_metadata,
                "source_provenance": {
                    "trips": self.downloader.source_provenance(),
                    **(
                        {"green_trips": self.green_downloader.source_provenance()}
                        if self.green_downloader is not None
                        else {}
                    ),
                    **(
                        {"hvfhv_trips": self.hvfhv_downloader.source_provenance()}
                        if self.hvfhv_downloader is not None
                        else {}
                    ),
                    **(
                        {"fhv_trips": self.fhv_downloader.source_provenance()}
                        if self.fhv_downloader is not None
                        else {}
                    ),
                },
            },
        )

        for table, path in self.tables.items():
            manifest.add_entry(
                table,
                path,
                row_count=row_counts.get(table, 0),
                sha256=self.downloader.output_digest(path) if table != "taxi_zones" else None,
                format="parquet" if codec else "tbl",
                metadata={"compression": codec}
                if codec
                else {
                    "csv_delimiter": ",",
                    "csv_has_header": True,
                    "csv_null_marker": "",
                    "csv_normalize_booleans": False,
                },
            )

        manifest.write()

    def get_queries(self, dialect: str | None = None) -> dict[str, str]:
        importlib.import_module("benchbox.sql_compat.rules.query_source.nyctaxi_variants")
        from benchbox.sql_compat.actions import CompatAction
        from benchbox.sql_compat.context import CompatibilityContext, Phase
        from benchbox.sql_compat.registry import REGISTRY
        from benchbox.sql_compat.rules.query_source.nyctaxi_variants import (
            CLICKHOUSE_FHV_BASE_VOLUME_SQL,
            CLICKHOUSE_RUSH_HOUR_SQL,
            CLICKHOUSE_TRIP_DURATION_SQL,
            CLICKHOUSE_TRIPS_BY_DOW_SQL,
            CLICKHOUSE_WEEKDAY_WEEKEND_SQL,
            STARROCKS_FHV_BASE_VOLUME_SQL,
            STARROCKS_RUSH_HOUR_SQL,
            STARROCKS_TRIP_DURATION_SQL,
            STARROCKS_TRIPS_BY_DOW_SQL,
            STARROCKS_WEEKDAY_WEEKEND_SQL,
        )

        queries = self.query_manager.get_queries()
        if not dialect:
            return queries

        d = dialect.lower()
        queries = {qid: self.translate_query_text(sql, dialect) for qid, sql in queries.items()}
        qm = self.query_manager
        _variants: dict[str, dict[str, str]] = {
            "starrocks": {
                "trips-by-day-of-week": STARROCKS_TRIPS_BY_DOW_SQL,
                "weekday-weekend-comparison": STARROCKS_WEEKDAY_WEEKEND_SQL,
                "rush-hour-analysis": STARROCKS_RUSH_HOUR_SQL,
                "trip-duration-analysis": STARROCKS_TRIP_DURATION_SQL,
                "fhv-base-volume": STARROCKS_FHV_BASE_VOLUME_SQL,
            },
            "clickhouse": {
                "trips-by-day-of-week": CLICKHOUSE_TRIPS_BY_DOW_SQL,
                "weekday-weekend-comparison": CLICKHOUSE_WEEKDAY_WEEKEND_SQL,
                "rush-hour-analysis": CLICKHOUSE_RUSH_HOUR_SQL,
                "trip-duration-analysis": CLICKHOUSE_TRIP_DURATION_SQL,
                "fhv-base-volume": CLICKHOUSE_FHV_BASE_VOLUME_SQL,
            },
        }
        for platform, platform_variants in _variants.items():
            if platform not in d:
                continue
            for query_id, legacy_sql in platform_variants.items():
                if query_id not in queries:
                    continue
                ctx = CompatibilityContext(
                    platform=platform,
                    platform_version=None,
                    benchmark="nyctaxi",
                    query_id=query_id,
                    phase=Phase.QUERY_SOURCE,
                    mode="sql",
                    dialect=dialect,
                )
                registry_decision = REGISTRY.resolve(ctx)
                if registry_decision is not None:
                    if registry_decision.action is CompatAction.SELECT_VARIANT:
                        variant_template = registry_decision.payload.variant_sql
                    else:
                        continue
                else:
                    variant_template = legacy_sql
                query_def = qm._active_queries[query_id]
                params = qm._generate_params(query_def, None, query_id)
                queries[query_id] = variant_template.format(**params)
        return queries

    def get_query(
        self,
        query_id: Union[int, str],
        *,
        params: dict[str, Any] | None = None,
        **kwargs,
    ) -> str:
        query_key = str(query_id)
        return self.query_manager.get_query(query_key, params)

    def get_schema(self) -> dict[str, dict[str, Any]]:
        active_tables = self._get_active_tables()
        return {k: v for k, v in NYC_TAXI_SCHEMA.items() if k in active_tables}

    def get_create_tables_sql(
        self,
        dialect: str = "standard",
        include_constraints: bool = True,
        time_partitioning: bool = False,
        tuning_config: Any = None,
    ) -> str:
        return get_create_tables_sql(
            dialect=dialect,
            include_constraints=include_constraints,
            time_partitioning=time_partitioning,
            taxi_types=self.taxi_types,
        )

    def get_benchmark_info(self) -> dict[str, Any]:
        return {
            "name": "NYC Taxi OLAP",
            "description": "NYC Taxi & Limousine Commission trip data for OLAP analytics",
            "reference": "https://www.nyc.gov/site/tlc/about/tlc-trip-record-data.page",
            "version": "1.0",
            "scale_factor": self.scale_factor,
            "year": self.year,
            "months": self.months or list(range(1, 13)),
            "num_queries": self.query_manager.get_query_count(),
            "query_categories": self.query_manager.get_categories(),
            "tables": self._get_active_tables(),
            "taxi_types": [t.value for t in self.taxi_types],
            "data_type": "synthetic" if self._synthetic_stats else "real",
            "dimensions": {
                "temporal": "pickup/dropoff timestamps",
                "geographic": "TLC taxi zones",
                "financial": "fares, tips, surcharges",
            },
        }

    def _get_active_tables(self) -> list[str]:
        tables = ["taxi_zones", "trips"]
        if TaxiType.GREEN in self.taxi_types:
            tables.append("green_trips")
        if TaxiType.HVFHV in self.taxi_types:
            tables.append("hvfhv_trips")
        if TaxiType.FHV in self.taxi_types:
            tables.append("fhv_trips")
        return tables

    def get_query_info(self, query_id: str) -> dict[str, Any]:
        return self.query_manager.get_query_info(query_id)

    def get_queries_by_category(self, category: str) -> list[str]:
        return self.query_manager.get_queries_by_category(category)

    def get_download_stats(self) -> dict:
        return self._synthetic_stats or self.downloader.get_download_stats()

    def manifest_matches_datagen_identity(self, manifest: dict[str, Any]) -> bool:
        provenance = manifest.get("source_provenance")
        sources = {entry.get("source") for entry in provenance.values()} if isinstance(provenance, dict) else set()
        if sources & {"synthetic", "mixed"}:
            return (
                manifest.get("generator_backend") == NATIVE_BACKEND_NAME
                and self.year == PINNED_SOURCE_YEAR
                and (not self.months or sorted(self.months) == PINNED_SOURCE_MONTHS)
                and self.allow_synthetic_fallback
                and sources == {"synthetic"}
                and manifest.get("native_seed") == self.seed
                and set(manifest.get("tables", {})) == set(self._get_active_tables())
                and self._synthetic_source().manifest_matches_datagen_identity(manifest)
            )
        formats = [set(data.get("formats") or {}) for data in (manifest.get("tables") or {}).values()]
        if not any("parquet" in names and not DELIMITED_FORMATS & names for names in formats):
            return True
        codec = self._requested_parquet_codec()
        return codec is not None and manifest_matches_plain_output(manifest, "parquet", codec)

    def _load_data(self, connection: DatabaseConnection) -> None:
        logger = logging.getLogger(__name__)

        if not self.tables:
            raise ValueError("No data has been generated. Call generate_data() first.")

        logger.info("Loading NYC Taxi data into database...")

        table_order = ["taxi_zones", "trips"]
        if TaxiType.GREEN in self.taxi_types:
            table_order.append("green_trips")
        if TaxiType.HVFHV in self.taxi_types:
            table_order.append("hvfhv_trips")
        if TaxiType.FHV in self.taxi_types:
            table_order.append("fhv_trips")
        plan = plan_table_loads(connection, self.tables, table_order)

        try:
            schema_sql = self.get_create_tables_sql()
            if ";" in schema_sql:
                statements = [stmt.strip() for stmt in schema_sql.split(";") if stmt.strip()]
                for statement in statements:
                    connection.execute(statement)
            else:
                connection.execute(schema_sql)
            connection.commit()
            logger.info("Created NYC Taxi database schema")
        except Exception as e:
            logger.error(f"Failed to create database schema: {e}")
            raise

        total_rows = 0
        loaded_tables = 0

        for table_name in table_order:
            if table_name not in self.tables:
                logger.warning(f"Skipping {table_name} - no data file found")
                continue

            file_format, data_files = plan[table_name]
            if not data_files:
                logger.warning(f"Skipping {table_name} - data file does not exist: {self.tables[table_name]}")
                continue

            try:
                logger.info(f"Loading data for {table_name}...")
                load_delimited = partial(self._load_table_data, connection, table_name)
                rows_loaded = load_planned_table(
                    connection, self, table_name, file_format, data_files, load_delimited, skip_header=True
                )

                total_rows += rows_loaded
                loaded_tables += 1
                logger.info(f"Loaded {rows_loaded:,} rows into {table_name}")

            except Exception as e:
                logger.error(f"Failed to load data for {table_name}: {e}")
                raise

        try:
            connection.commit()
            logger.info(f"Successfully loaded {total_rows:,} total rows across {loaded_tables} tables")
        except Exception as e:
            logger.error(f"Failed to commit data loading transaction: {e}")
            raise

    def _load_table_data(self, connection: DatabaseConnection, table_name: str, data_file: Path) -> int:
        if table_name not in NYC_TAXI_SCHEMA:
            raise ValueError(f"Unknown table: {table_name}")
        table_schema = NYC_TAXI_SCHEMA[table_name]
        column_names = list(table_schema["columns"].keys())
        num_columns = len(column_names)

        placeholders = ", ".join(["?" for _ in range(num_columns)])
        insert_sql = f"INSERT INTO {table_name} VALUES ({placeholders})"

        rows_loaded = 0

        with open_delimited(data_file) as f:
            reader = csv.reader(f)
            next(reader, None)

            rows_skipped = 0
            for row in reader:
                if len(row) != num_columns:
                    rows_skipped += 1
                    continue

                connection.execute(insert_sql, row)
                rows_loaded += 1

        if rows_skipped:
            logging.getLogger(__name__).warning(
                "Skipped %d malformed rows in %s (expected %d columns)",
                rows_skipped,
                table_name,
                num_columns,
            )
        return rows_loaded


from benchbox.core.hooks.benchmark_hooks import (
    BenchmarkHookRegistry,
    BenchmarkOptionSpec,
    parse_bool,
    parse_enum_list,
    parse_int,
    parse_int_list,
)

BenchmarkHookRegistry.register_option_specs(
    "nyctaxi",
    BenchmarkOptionSpec(
        name="taxi_types",
        parser=parse_enum_list(TaxiType),
        help="Taxi data types to load (yellow,green,hvfhv,fhv)",
        aliases=("taxi-types",),
    ),
    BenchmarkOptionSpec(
        name="year",
        parser=parse_int,
        default=2019,
        help="Year of TLC data (2019-2025)",
    ),
    BenchmarkOptionSpec(
        name="months",
        parser=parse_int_list,
        help="Months to include, comma-separated (1-12)",
    ),
    BenchmarkOptionSpec(
        name="seed",
        parser=parse_int,
        help="Random seed for reproducibility",
    ),
    BenchmarkOptionSpec(
        name="force_regenerate",
        parser=lambda v: v.strip().lower() in ("true", "1", "yes"),
        help="Force data regeneration",
        aliases=("force-regenerate",),
    ),
    BenchmarkOptionSpec(
        name="allow_synthetic_fallback",
        parser=parse_bool,
        default=False,
        help="Generate synthetic data with benchbox-datagen when a TLC download fails",
        aliases=("allow-synthetic-fallback",),
    ),
    benchmark_class=NYCTaxiBenchmark,
)
