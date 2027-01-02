# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

import logging
from collections.abc import Callable, Iterable
from dataclasses import replace
from importlib import metadata
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    Optional,
    Union,
)

if TYPE_CHECKING:
    from benchbox.core.tuning.interface import UnifiedTuningConfiguration

from benchbox.base import BaseBenchmark, GeneratorOutputDirMixin
from benchbox.core.loaded_data import sql_money_type
from benchbox.core.native_organization import pop_data_organization_config
from benchbox.core.results.models import BenchmarkResults
from benchbox.core.results.status import (
    CLI_FAILURE_VALIDATION_STATUSES,
    normalize_validation_status,
    validation_status_is_non_clean,
)
from benchbox.core.results.tpcdi_audit import TPCDI_AUDIT_ROLE_SUT
from benchbox.core.tpcdi.audit import FAILED_STATUS, AuditOutcome, run_audit
from benchbox.core.tpcdi.config import TPCDIConfig
from benchbox.core.tpcdi.etl.incremental import INCREMENTAL_INGEST_STEPS
from benchbox.core.tpcdi.etl.ingest_spec import resolve_paths
from benchbox.core.tpcdi.etl.staging import INGEST_STEPS, batch_directory
from benchbox.core.tpcdi.export import export_warehouse
from benchbox.core.tpcdi.hooks import TPCDIRuntime
from benchbox.core.tpcdi.phases import PhaseRecord, check_staging, run_initialization, staging_is_unchanged
from benchbox.core.tpcdi.platform_profile import EXECUTION_DATAFRAME, TPCDIPlatformProfile
from benchbox.core.tpcdi.result_block import build_tpcdi_evidence
from benchbox.core.tpcdi.run_gate import tpcdi_runtime
from benchbox.core.tpcdi.schema import (
    TABLES,
    get_all_create_table_sql,
)
from benchbox.core.tpcdi.sources import downsample, input_layout
from benchbox.core.tpcdi.sources.staging import (
    StagingOutputError,
    StagingResult,
    generate as generate_staging,
    source_generator,
)
from benchbox.core.tpcdi.validity import Validity, combined_status, evaluate_validity
from benchbox.core.tpcdi.visibility import VisibilityRunner
from benchbox.utils.clock import elapsed_seconds, mono_time
from benchbox.utils.datagen_backend import (
    NATIVE_BACKEND_NAME,
    BoundDatagenBackend,
    get_default_datagen_backend,
    reject_legacy_backend_request,
    resolve_bound_backend,
    resolve_installed_package_version,
)
from benchbox.utils.datagen_contract import bundle_contract_record
from benchbox.utils.path_utils import resolve_benchmark_runs_dir
from benchbox.utils.printing import emit
from benchbox.utils.run_deadline import enter_run_phase, own_run_deadline

SOURCE_STAGING_DIRECTORY = "digen"
NATIVE_SOURCE_DIRECTORY = "tpcdi-{producer}-{version}-sf3"


class TPCDIBenchmark(GeneratorOutputDirMixin, BaseBenchmark):
    SKIP_DATA_LOADING = True

    def __init__(
        self,
        scale_factor: float = 1.0,
        output_dir: Optional[Union[str, Path]] = None,
        config: Optional[TPCDIConfig] = None,
        **kwargs: Any,
    ):
        kwargs = dict(kwargs)
        organization = pop_data_organization_config(kwargs, __name__, output_format="text")
        self._layout_request = None if organization is None else input_layout.request_from(organization)
        self._input_layout: Optional[input_layout.InputLayout] = None
        codec, level = kwargs.get("compression_type"), kwargs.get("compression_level")
        requested = self._layout_request is not None and codec == self._layout_request.codec and level is None
        input_layout.refuse_unused_settings(
            compression=bool(kwargs.get("compress_data")) and codec != "none" and not requested,
            table_format=kwargs.get("table_format"),
        )
        quiet = kwargs.pop("quiet", False)

        super().__init__(scale_factor, quiet=quiet, **kwargs)

        self._name = "TPC-DI Benchmark"
        self._version = "1.0"
        self._description = "TPC-DI (Data Integration) Benchmark - Tests ETL and data integration performance"

        self.csv_normalize_booleans: bool = True

        if config is None:
            self.config = TPCDIConfig(
                scale_factor=scale_factor,
                output_dir=Path(output_dir) if isinstance(output_dir, str) else output_dir,
            )
        else:
            self.config = config

        self.output_dir = self.config.output_dir
        self.config.create_directories()
        assert self.output_dir is not None

        self.scale_factor = self.config.scale_factor

        self.tables: dict[str, Any] = {}
        self._source_staging_dir: Optional[Path] = None
        self._staging_manifest: dict[str, Any] | None = None
        self._table_statistics: dict[str, int] = {}
        self._money_type: Optional[str] = None
        self._initialization: Optional[PhaseRecord] = None
        self._measured_phases: (
            tuple[PhaseRecord, tuple[PhaseRecord, PhaseRecord, PhaseRecord], VisibilityRunner] | None
        ) = None
        self._power_evidence: tuple[dict[str, Any], dict[str, float | int] | None, str] | None = None
        self._server_version: str | None = None
        self._profile: TPCDIPlatformProfile | None = None
        if get_default_datagen_backend("tpcdi", scale_factor=self.scale_factor) == "native":
            self.datagen_binding = BoundDatagenBackend("native", resolve_installed_package_version(NATIVE_BACKEND_NAME))

    def _sync_output_dir_to_generators(self, path: Any) -> None:
        super()._sync_output_dir_to_generators(path)
        config = getattr(self, "config", None)
        if config is None:
            return
        config.output_dir = path
        self.source_dir = config.source_dir
        self.staging_dir = config.staging_dir
        self.warehouse_dir = config.warehouse_dir

    @property
    def source_staging_dir(self) -> Path:
        return self._source_staging_dir or self.config.source_dir / SOURCE_STAGING_DIRECTORY

    @source_staging_dir.setter
    def source_staging_dir(self, value: Union[str, Path]) -> None:
        self._source_staging_dir = Path(value)

    @property
    def etl_source_dir(self) -> Path:
        return self._input_layout.directory if self._input_layout else self.source_staging_dir

    def source_files(self) -> dict[str, list[str]]:
        reads = [(step, downsample.HISTORICAL_BATCH) for step in INGEST_STEPS]
        reads += [(step, batch) for batch in downsample.INCREMENTAL_BATCHES for step in INCREMENTAL_INGEST_STEPS]
        files: dict[str, list[str]] = {}
        for step, batch in reads:
            source = batch_directory(self.etl_source_dir, batch) / step.source
            files.setdefault(step.table, []).extend(resolve_paths(str(source)))
        return files

    def _prepare_input_layout(self) -> None:
        assert self._staging_manifest is not None
        recorded = self._staging_manifest.get("source", {}).get("requested_parts")
        requested = self._native_source_parts()
        if recorded is not None and recorded != requested:
            raise StagingOutputError(
                f"TPC-DI staging was generated with parts={recorded}, not parts={requested}; "
                "regenerate staging with the requested input layout"
            )
        if self._layout_request is not None:
            assert self._profile is not None
            input_layout.refuse_untested_platform(self._profile.platform)
            self._input_layout = input_layout.prepare(
                self.source_staging_dir, self.config.source_dir, self._layout_request
            )

    def release_input_layout(self) -> None:
        if self._input_layout:
            self._input_layout.remove()

    def run_skipped_data_load(self, adapter: Any, connection: Any) -> dict[str, int]:
        runtime = tpcdi_runtime(adapter)
        self._profile = runtime.profile
        self._measured_phases = None
        self._power_evidence = None
        self._table_statistics = {}
        self._money_type = None
        self._staging_manifest = check_staging(self.source_staging_dir, scale_factor=self.scale_factor)
        self._prepare_input_layout()
        adapter.record_queried_files(self.source_files())
        if self._input_layout:
            adapter.read_queried_files_before_removal()
        self._initialization = run_initialization(connection, runtime=runtime)
        return {}

    def take_initialization_record(self) -> Optional[PhaseRecord]:
        record, self._initialization = self._initialization, None
        return record

    def record_measured_phases(
        self,
        initialization: PhaseRecord,
        phases: tuple[PhaseRecord, PhaseRecord, PhaseRecord],
        visibility: VisibilityRunner,
    ) -> None:
        self._measured_phases = (initialization, phases, visibility)

    def measured_money_type(self) -> Optional[str]:
        return self._money_type

    def _sql_warehouse_money_type(self, adapter: Any, connection: Any) -> str:
        def column_types(connection: Any, table: str) -> Iterable[tuple[str, str]]:
            stored = adapter.resolve_physical_table(table, connection)
            return adapter.loaded_column_types(connection, stored)

        return sql_money_type(
            self, "tpcdi", connection, tuple(TABLES), column_types, adapter.declared_decimal_money_type
        )

    def _delta_warehouse_money_type(self) -> str:
        from deltalake import DeltaTable

        from benchbox.core.tpcdi.dataframe.delta_warehouse import DELTA_TABLES, DeltaWarehouse
        from benchbox.core.tpcdi.dataframe.power import DELTA_DIRECTORY

        warehouse = DeltaWarehouse(Path(self.config.warehouse_dir) / DELTA_DIRECTORY)

        def column_types(_connection: Any, table: str) -> Iterable[tuple[str, str]]:
            return [(field.name, str(field.type.type)) for field in DeltaTable(warehouse.path(table)).schema().fields]

        return sql_money_type(self, "tpcdi", None, DELTA_TABLES, column_types)

    def complete_power_test(self, adapter: Any, connection: Any) -> Optional[tuple[str, str, int]]:
        runtime = tpcdi_runtime(adapter)
        return self.finish_power_test(
            connection,
            audit_runtime=runtime,
            export_runtime=runtime,
            audit_engine=TPCDI_AUDIT_ROLE_SUT,
            row_count=lambda name: int(adapter.get_table_row_count(connection, name)),
            tables=tuple(TABLES),
            read_money_type=lambda: self._sql_warehouse_money_type(adapter, connection),
        )

    def finish_power_test(
        self,
        connection: Any,
        *,
        audit_runtime: TPCDIRuntime,
        export_runtime: TPCDIRuntime,
        audit_engine: str,
        row_count: Callable[[str], int],
        tables: tuple[str, ...],
        read_money_type: Optional[Callable[[], str]] = None,
    ) -> Optional[tuple[str, str, int]]:
        if self._measured_phases is None:
            return None
        (initialization, phases, visibility), self._measured_phases = self._measured_phases, None
        first, last = phases[0], phases[-1]
        try:
            audit_runtime.hooks.audit_starting(connection)
            visibility.run_audit_query()
            audit_started = mono_time()
            outcome = run_audit(connection, self.source_staging_dir, latest_batch=last.batch_id, runtime=audit_runtime)
            audit_runtime.hooks.audit_finished(connection)
            emit(f"TPC-DI automated audit finished in {elapsed_seconds(audit_started):.1f} seconds")
            engine = audit_runtime.profile.sql_engine
            if engine:
                emit(
                    f"{engine} runs this TPC-DI SQL; the {audit_runtime.profile.platform} result is not from a separate SQL engine."
                )
        finally:
            visibility.close()
        export_warehouse(export_runtime, connection)
        validity = evaluate_validity(
            (initialization, *phases),
            visibility.evidence(iu1_start=first.completed_mono, iu2_end=last.completed_mono),
        )
        manifest = self._staging_manifest
        assert manifest is not None
        unchanged = staging_is_unchanged(self.source_staging_dir, manifest)
        if not unchanged:
            validity = replace(validity, reasons=(*validity.reasons, "TPC-DI source staging changed after loading"))
        self._table_statistics = {}
        for name in tables:
            try:
                self._table_statistics[name] = row_count(name)
            except Exception as exc:
                logging.getLogger(__name__).warning("Could not count the rows in TPC-DI table %s: %s", name, exc)
                self._table_statistics[name] = None
        self._money_type = (read_money_type or self._delta_warehouse_money_type)()
        self.record_power_phases(
            initialization, phases, outcome, validity, staging_unchanged=unchanged, audit_engine=audit_engine
        )
        return (
            initialization.completed_at.isoformat(),
            last.completed_at.isoformat(),
            int((last.completed_mono - initialization.completed_mono) * 1000),
        )

    def record_power_phases(
        self,
        initialization: PhaseRecord,
        phases: tuple[PhaseRecord, PhaseRecord, PhaseRecord],
        outcome: AuditOutcome,
        validity: Validity,
        *,
        staging_unchanged: bool,
        audit_engine: str = TPCDI_AUDIT_ROLE_SUT,
    ) -> None:
        manifest = self._staging_manifest
        assert manifest is not None
        assert self._profile is not None
        evidence, metrics = build_tpcdi_evidence(
            manifest,
            (initialization, *phases),
            outcome,
            validity,
            self._profile,
            staging_unchanged=staging_unchanged,
            audit_engine=audit_engine,
            input_layout=self._input_layout.as_dict() if self._input_layout else None,
        )
        self._power_evidence = (evidence, metrics, combined_status(outcome, validity))

    def create_enhanced_benchmark_result(
        self,
        platform: str,
        query_results: list[dict[str, Any]],
        execution_metadata: Optional[dict[str, Any]] = None,
        phases: Optional[dict[str, dict[str, Any]]] = None,
        resource_utilization: Optional[dict[str, Any]] = None,
        performance_characteristics: Optional[dict[str, Any]] = None,
        duration_seconds: Optional[float] = None,
        **kwargs: Any,
    ) -> BenchmarkResults:
        applied_status: Optional[str] = None
        power_evidence, self._power_evidence = self._power_evidence, None
        if power_evidence is not None:
            execution_metadata = {"mode": "sql", **(execution_metadata or {})}
            status = power_evidence[2]
            incoming = normalize_validation_status(kwargs.get("validation_status"))
            if incoming not in CLI_FAILURE_VALIDATION_STATUSES and (
                status == FAILED_STATUS or not validation_status_is_non_clean(incoming)
            ):
                kwargs["validation_status"] = applied_status = status
            if not kwargs.get("table_statistics"):
                kwargs["table_statistics"] = self._table_statistics
        result = super().create_enhanced_benchmark_result(
            platform,
            query_results,
            execution_metadata,
            phases,
            resource_utilization,
            performance_characteristics,
            duration_seconds,
            **kwargs,
        )
        if power_evidence is not None:
            self._attach_power_evidence(result, power_evidence)
            if applied_status is not None:
                result.validation_status = applied_status
        return result

    def _attach_power_evidence(
        self, result: BenchmarkResults, power_evidence: tuple[dict[str, Any], dict[str, float | int] | None, str]
    ) -> None:
        manifest = self._staging_manifest
        assert manifest is not None
        result.data_generation_version = manifest["source"]["data_generation_version"]
        result.data_generation_hash = manifest["manifest_hash"]
        backend, backend_version = source_generator(manifest["source"])
        result.data_generator_backend = backend
        result.data_generator_backend_version = backend_version
        result.data_generator_output_contract = (
            bundle_contract_record(
                "tpcdi",
                manifest["source"],
                manifest["source"].get("source_scale_factor", manifest["scale_factor"]),
            )
            or None
        )
        result.manifest_hash = manifest["manifest_hash"]
        result.tpcdi, result.tpcdi_metrics = power_evidence[0], power_evidence[1]

    def supports_dataframe_mode(self) -> bool:
        return True

    def skip_dataframe_data_loading(self) -> bool:
        return True

    def _check_server_version(self, profile: TPCDIPlatformProfile) -> None:
        from packaging.version import InvalidVersion, Version

        from benchbox.core.run_service import RunRefusedError

        found = self._server_version
        try:
            actual = Version(found or "")
        except InvalidVersion as error:
            raise RunRefusedError(
                f"Cannot verify the TPC-DI server version for {profile.platform}: {found!r}"
            ) from error
        if actual >= Version(profile.qualified_version):
            return
        raise RunRefusedError(
            f"TPC-DI on {profile.platform} needs server version {profile.qualified_version} or newer; found {found}. "
            f"Start the tested server, for example with docker/{profile.platform}/docker-compose.yml."
        )

    def execute_dataframe_workload(
        self,
        *,
        ctx: Any,
        adapter: Any,
        benchmark_config: Any,
        query_filter: Optional[set[str]] = None,
        monitor: Any = None,
        run_options: Any = None,
    ) -> list[dict[str, Any]]:
        from benchbox.core.tpcdi.dataframe.power import execute_dataframe_power_test

        _ = (benchmark_config, query_filter, monitor, run_options)
        server_version = getattr(adapter, "server_version", None)
        self._server_version = server_version() if server_version else None
        create_etl_context = getattr(adapter, "create_etl_context", None)
        return execute_dataframe_power_test(self, adapter, create_etl_context() if create_etl_context else ctx)

    def finalize_dataframe_result(self, result: BenchmarkResults) -> None:
        power_evidence, self._power_evidence = self._power_evidence, None
        if power_evidence is None:
            return
        incoming = normalize_validation_status(result.validation_status)
        status = power_evidence[2]
        self._attach_power_evidence(result, power_evidence)
        recorded = dict(result.execution_metadata or {})
        if incoming not in CLI_FAILURE_VALIDATION_STATUSES or status == FAILED_STATUS:
            result.validation_status = status
            phase_status = dict(recorded.get("phase_status") or {})
            phase_status["validation"] = {**phase_status.get("validation", {}), "status": status}
            recorded["phase_status"] = phase_status
        if not result.table_statistics:
            result.table_statistics = self._table_statistics
        assert self._profile is not None
        result.execution_metadata = recorded
        platform_info = dict(result.platform_info or {})
        configuration = dict(platform_info.get("configuration") or {})
        packages = sorted({self._profile.engine_package, *self._profile.companion_packages})
        configuration["tpcdi_engine_versions"] = {package: metadata.version(package) for package in packages}
        if self._server_version:
            platform_info["platform_version"] = self._server_version
        result.platform_info = {**platform_info, "configuration": configuration}

    def begin_dataframe_run(self, profile: TPCDIPlatformProfile) -> dict[str, Any]:
        if profile.server_engine and profile.execution_mode == EXECUTION_DATAFRAME:
            self._check_server_version(profile)
        self._profile = profile
        self._measured_phases = None
        self._power_evidence = None
        self._table_statistics = {}
        self._money_type = None
        self._staging_manifest = check_staging(self.source_staging_dir, scale_factor=self.scale_factor)
        self._prepare_input_layout()
        return self._staging_manifest

    def generate_data(
        self,
        tables: Optional[list[str]] = None,
        output_format: str = "csv",
        seed: Optional[int] = None,
    ) -> list[Union[str, Path]]:
        result = self.generate_source_data()
        return [result.output_dir]

    def get_queries(self, dialect: Optional[str] = None) -> dict[str, str]:
        return {}

    def get_query(self, query_id: Union[int, str], *, params: Optional[dict[str, Any]] = None) -> str:
        raise ValueError(f"TPC-DI defines no BenchBox queries: {query_id}")

    def run_benchmark(
        self,
        connection: Any,
        query_ids: Optional[list[Union[int, str]]] = None,
        fetch_results: bool = False,
        setup_database: bool = True,
    ) -> dict[str, Any]:
        raise ValueError("TPC-DI defines no BenchBox queries to run")

    def get_schema(self, dialect: str = "standard") -> dict[str, dict[str, Any]]:
        return TABLES

    def get_create_tables_sql(
        self,
        dialect: str = "standard",
        tuning_config: Optional["UnifiedTuningConfiguration"] = None,
    ) -> str:
        if tuning_config is not None:
            try:
                enable_primary_keys = tuning_config.primary_keys.enabled
                enable_foreign_keys = tuning_config.foreign_keys.enabled
            except AttributeError as e:
                raise RuntimeError(
                    f"Invalid tuning_config object (missing primary_keys or foreign_keys attributes): {e}"
                ) from e
            if enable_primary_keys or enable_foreign_keys:
                self.log_very_verbose(
                    "TPC-DI declares no primary or foreign keys, so the requested key constraints add nothing "
                    f"to the schema: primary_keys={enable_primary_keys}, foreign_keys={enable_foreign_keys}"
                )
        return get_all_create_table_sql(dialect)

    def shared_native_source_dir(self) -> Path:
        version = resolve_installed_package_version(NATIVE_BACKEND_NAME) or "unversioned"
        name = NATIVE_SOURCE_DIRECTORY.format(producer=NATIVE_BACKEND_NAME, version=version)
        datagen_base = resolve_benchmark_runs_dir() / "datagen"
        if Path(self.output_dir).parent == datagen_base:
            return datagen_base / name
        return self.config.source_dir / name

    def _native_source_parts(self) -> int:
        if self._layout_request is None or self.scale_factor < downsample.SOURCE_SCALE:
            return 1
        return self._layout_request.native_parts

    def generate_source_data(self, timeout_seconds: Optional[int] = None) -> StagingResult:
        with own_run_deadline(timeout_seconds):
            enter_run_phase("generate")
            backend = resolve_bound_backend(self).name
            reject_legacy_backend_request("tpcdi", backend)
            staging = self.config.source_dir / SOURCE_STAGING_DIRECTORY
            if self.scale_factor >= downsample.SOURCE_SCALE:
                return generate_staging(self.scale_factor, staging, parts=self._native_source_parts())
            return downsample.generate(self.scale_factor, staging, self.shared_native_source_dir())
