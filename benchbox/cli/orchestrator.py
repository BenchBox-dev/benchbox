# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional, Union

if TYPE_CHECKING:
    from benchbox.base import BaseBenchmark

from benchbox.cli.config import DirectoryManager
from benchbox.core.benchmark_loader import (
    get_benchmark_instance,
    get_core_benchmark_class,
    instantiate_benchmark_class,
)
from benchbox.core.config import BenchmarkConfig, RunConfig
from benchbox.core.deployment import DEPLOYMENT_SELECTOR_OPTION, configured_deployment
from benchbox.core.hooks.platform_hooks import PlatformHookRegistry
from benchbox.core.platform_config import (
    DATABASE_ONLY_PLATFORM_OPTIONS,
    get_platform_config as _core_get_platform_config,
)
from benchbox.core.platform_manifest import get_all_platform_aliases
from benchbox.core.platform_registry import PlatformRegistry
from benchbox.core.results.models import BenchmarkResults
from benchbox.core.run_service import (
    RunRefusedError,
    build_unfinished_result,
    execute_run,
    resolve_lifecycle_phases,
    resolve_run_config,
)
from benchbox.core.schemas import ExecutionContext
from benchbox.platforms import get_adapter, get_platform_adapter
from benchbox.utils.cloud_storage import is_databricks_path
from benchbox.utils.native_datagen import bind_datagen_backend
from benchbox.utils.printing import quiet_console
from benchbox.utils.scale_factor import format_scale_factor
from benchbox.utils.verbosity import VerbositySettings

console = quiet_console


def resolved_deployment_mode(database_config) -> Optional[str]:
    return configured_deployment(database_config)


def _build_failure_result(config: BenchmarkConfig, exc: Exception) -> BenchmarkResults:
    return build_unfinished_result(
        config, platform="unknown", validation_status="FAILED", validation_details={"error": str(exc)}
    )


def _local_datagen_name(benchmark: Any, benchmark_name: str) -> str:
    if getattr(benchmark, "GENERATES_OWN_OUTPUT", False):
        return benchmark_name.lower()
    data_source = getattr(benchmark, "get_data_source_benchmark", lambda: None)()
    return (data_source or benchmark_name).lower()


def _data_folder_name(benchmark_class: Any, benchmark_name: str) -> str:
    resolver = getattr(benchmark_class, "data_folder_name", None)
    folder_name = resolver(benchmark_name) if callable(resolver) else None
    return folder_name if isinstance(folder_name, str) else benchmark_name.lower()


class BenchmarkOrchestrator:
    def __init__(self, base_dir: Optional[str] = None, non_interactive: bool = False):
        self.console = quiet_console
        self.directory_manager = DirectoryManager(base_dir)
        self.custom_output_dir = None
        self._verbosity = VerbositySettings.default()
        self._non_interactive = non_interactive

    def set_verbosity(self, settings: VerbositySettings) -> None:

        self._verbosity = settings

    def _get_benchmark_class(self, benchmark_name: str):
        return get_core_benchmark_class(benchmark_name)

    def _get_benchmark_instance(self, config: BenchmarkConfig, system_profile):
        benchmark_class = self._get_benchmark_class(config.name)

        opts = getattr(config, "options", {}) or {}
        benchmark_options = dict(opts.get("benchmark_options", {}))

        from benchbox.cli.benchmark_hooks import BenchmarkHookRegistry

        registered_specs = BenchmarkHookRegistry.list_option_specs(config.name)
        if "seed" in registered_specs and "seed" not in benchmark_options and opts.get("seed") is not None:
            benchmark_options["seed"] = opts["seed"]

        construction_output_dir = self._resolve_construction_output_dir(config, benchmark_class)

        benchmark_instance = get_benchmark_instance(
            config,
            system_profile,
            benchmark_class=benchmark_class,
            output_dir=construction_output_dir,
            verbose=self._verbosity.level,
            quiet=self._verbosity.quiet,
            benchmark_options=benchmark_options,
            instantiate_fn=instantiate_benchmark_class,
        )

        if getattr(benchmark_class, "DATA_SOURCE_BENCHMARK", None) is None:
            source_name = _local_datagen_name(benchmark_instance, config.name)
            if source_name != config.name.lower() and self.custom_output_dir is None:
                shared_path = self._resolve_local_datagen_path(source_name, config)
                benchmark_instance.output_dir = shared_path

        if opts.get("datagen_backend") is not None:
            bind_datagen_backend(
                benchmark_instance,
                str(opts["datagen_backend"]),
                str(opts["datagen_backend_version"]) if opts.get("datagen_backend_version") is not None else None,
            )

        return benchmark_instance

    def _resolve_local_datagen_path(self, source_name: str, config: BenchmarkConfig) -> Path:
        base_path = self.directory_manager.get_datagen_path(source_name, config.scale_factor)
        opts = getattr(config, "options", None) or {}
        backend = opts.get("datagen_backend")
        if backend is not None and str(backend).lower() != "legacy":
            from benchbox.utils.datagen_backend import resolve_backend_output_dir

            return resolve_backend_output_dir(
                base_path,
                source_name,
                backend=str(backend),
                scale_factor=config.scale_factor,
                backend_version=opts.get("datagen_backend_version"),
                parquet_writer=opts.get("parquet_writer"),
            )
        return base_path

    def _resolve_construction_output_dir(self, config: BenchmarkConfig, benchmark_class) -> Optional[Union[str, Path]]:
        if self.custom_output_dir:
            from benchbox.utils.cloud_storage import is_cloud_path

            if is_cloud_path(self.custom_output_dir):
                return None
            return self._retarget_local_output(self.custom_output_dir, config, benchmark_class)

        folder_name = _data_folder_name(benchmark_class, config.name)
        return self._resolve_local_datagen_path(folder_name, config)

    @staticmethod
    def _retarget_local_output(output_dir: str, config: BenchmarkConfig, benchmark_class) -> str:
        folder_name = _data_folder_name(benchmark_class, config.name)
        if folder_name == config.name.lower():
            return output_dir
        scale = format_scale_factor(config.scale_factor)
        path = Path(output_dir)
        if path.name.lower() != f"{config.name.lower()}_{scale}":
            return output_dir
        return str(path.with_name(f"{folder_name}_{scale}"))

    def _get_platform_config(
        self,
        database_config,
        system_profile,
        benchmark_name: Optional[str] = None,
        scale_factor: Optional[float] = None,
        tuning_config: Optional[Any] = None,
        benchmark: Optional["BaseBenchmark"] = None,
    ) -> dict[str, Any]:
        run_benchmark_name = benchmark_name
        if benchmark is not None:
            data_source = getattr(benchmark, "get_data_source_benchmark", lambda: None)()
            if data_source:
                benchmark_name = data_source

        platform_config = _core_get_platform_config(
            database_config,
            system_profile,
            benchmark_name=benchmark_name,
            scale_factor=scale_factor,
            tuning_config=tuning_config,
        )
        if run_benchmark_name and run_benchmark_name != benchmark_name:
            platform_config["run_benchmark_name"] = run_benchmark_name
        if self.custom_output_dir:
            from benchbox.utils.cloud_storage import is_cloud_path

            if not is_cloud_path(self.custom_output_dir):
                platform_config.setdefault("output_dir", self.custom_output_dir)
        return platform_config

    def _create_benchmark_instance(self, config: BenchmarkConfig, system_profile):
        return self._get_benchmark_instance(config, system_profile)

    def set_custom_output_dir(self, output_dir: str) -> None:
        self.custom_output_dir = output_dir

    def execute_benchmark(
        self,
        config: BenchmarkConfig,
        system_profile,
        database_config,
        phases_to_run=None,
        progress=None,
        execution_context: ExecutionContext | None = None,
    ) -> BenchmarkResults:

        self.console.print(f"[blue]Initializing {config.name} benchmark...[/blue]")

        try:
            benchmark = self._get_benchmark_instance(config, system_profile)
            self.console.print(
                f"[green]✅[/green] Loaded benchmark: [cyan]{getattr(benchmark, '_name', config.name)}[/cyan]"
            )
            self._warn_on_variant_comparability_issues(benchmark)

            platform_cfg = (
                self._get_platform_config(
                    database_config,
                    system_profile,
                    benchmark_name=config.name,
                    scale_factor=config.scale_factor,
                    tuning_config=config.options.get("unified_tuning_configuration") if config.options else None,
                    benchmark=benchmark,
                )
                if database_config is not None
                else None
            )

            self._apply_default_cloud_output_dir(database_config)
            output_root = self._resolve_output_root(config, benchmark, platform_cfg)

            self._warn_on_execute_without_load(config, database_config, phases_to_run)

            opts = getattr(config, "options", {}) or {}
            monitor = progress.get_monitor() if progress is not None else None

            def build_adapter(*, execution_mode, output_root, phases):
                return self._build_platform_adapter(
                    database_config, execution_mode, output_root, opts, platform_cfg, benchmark, phases, config
                )

            return execute_run(
                config=config,
                benchmark_instance=benchmark,
                database_config=database_config,
                system_profile=system_profile,
                platform_config=platform_cfg,
                output_root=output_root,
                phases_to_run=phases_to_run,
                adapter_factory=build_adapter,
                verbosity=self._verbosity,
                monitor=monitor,
                execution_context=execution_context,
            )

        except RunRefusedError:
            raise
        except Exception as e:
            if database_config and self._should_offer_credential_setup(database_config, e):
                if self._offer_and_run_credential_setup(database_config.type):
                    self.console.print("[cyan]Retrying benchmark execution with new credentials...[/cyan]\n")
                    return self.execute_benchmark(
                        config=config,
                        database_config=database_config,
                        system_profile=system_profile,
                        phases_to_run=phases_to_run,
                        execution_context=execution_context,
                    )

            self.console.print(f"[red]❌ Benchmark execution failed: {e}[/red]")
            return _build_failure_result(config, e)

    def _warn_on_variant_comparability_issues(self, benchmark) -> None:
        info_getter = getattr(benchmark, "get_benchmark_info", None)
        if info_getter is None:
            return
        try:
            summary = (info_getter() or {}).get("variant_comparability") or {}
        except Exception:
            return
        issue_count = summary.get("issue_count")
        if not issue_count:
            return
        self.console.print(
            "[yellow]⚠️  Read-primitives variant contracts report "
            f"{issue_count} comparability issue(s); cross-dialect comparisons "
            "for the affected queries may not be like-for-like.[/yellow]"
        )

    def _warn_on_execute_without_load(self, config, database_config, phases_to_run) -> None:
        if database_config is None:
            return
        phases = resolve_lifecycle_phases(phases_to_run)
        if not (phases.execute and not phases.load):
            return
        test_execution_type = getattr(config, "test_execution_type", "standard")
        readonly_tests = ["power", "throughput"]
        cloud_platforms = ["databricks", "snowflake", "bigquery", "redshift"]
        if test_execution_type not in readonly_tests and database_config.type.lower() in cloud_platforms:
            self.console.print(
                "[yellow]⚠️  Executing without load phase - assuming data already exists in database[/yellow]"
            )

    def _apply_default_cloud_output_dir(self, database_config) -> None:
        if self.custom_output_dir or not database_config:
            return
        from benchbox.security.credentials import CredentialManager

        deployment_mode = resolved_deployment_mode(database_config)
        if not PlatformRegistry.requires_cloud_storage_for_deployment(database_config.type, deployment_mode):
            return
        cred_manager = CredentialManager()
        if not cred_manager.has_credentials(database_config.type):
            return
        creds = cred_manager.get_platform_credentials(database_config.type)
        default_output = creds.get("default_output_location") if creds else None
        if default_output:
            self.custom_output_dir = default_output
            self.console.print(f"[dim]Using default output location from credentials: {default_output}[/dim]")

    def _resolve_output_root(self, config: BenchmarkConfig, benchmark, platform_cfg):
        if self.custom_output_dir:
            return self._resolve_custom_output_root(config, benchmark, platform_cfg)

        data_source = getattr(benchmark, "get_data_source_benchmark", lambda: None)()
        if data_source:
            return None
        return str(self._resolve_local_datagen_path(config.name.lower(), config))

    def _resolve_custom_output_root(self, config: BenchmarkConfig, benchmark, platform_cfg):
        from benchbox.utils.cloud_storage import is_cloud_path

        if not is_cloud_path(self.custom_output_dir):
            return self._retarget_local_output(self.custom_output_dir, config, self._get_benchmark_class(config.name))

        source_name = _local_datagen_name(benchmark, config.name)
        local_cache_path = self._resolve_local_datagen_path(source_name, config)

        if is_databricks_path(self.custom_output_dir):
            from benchbox.utils.cloud_storage import DatabricksPath

            output_root = DatabricksPath(local_cache_path, self.custom_output_dir)
        else:
            from benchbox.utils.cloud_storage import CloudStagingPath

            output_root = CloudStagingPath(local_cache_path, self.custom_output_dir)
            self.console.print(f"[dim]Using local cache: {local_cache_path}[/dim]")
            self.console.print(f"[dim]Cloud target: {self.custom_output_dir}[/dim]")

        if platform_cfg is not None:
            platform_cfg["staging_root"] = self.custom_output_dir
        return output_root

    def _build_platform_adapter(
        self, database_config, execution_mode, output_root, opts, platform_cfg, benchmark, phases, config
    ):
        if database_config is None or not (phases.load or phases.execute or phases.qualify):
            return None
        if execution_mode == "dataframe":
            self.console.print("[cyan]Using DataFrame execution mode[/cyan]")
            platform_key = database_config.type.lower()
            registered_option_names = PlatformHookRegistry.list_option_specs(
                get_all_platform_aliases().get(platform_key, platform_key)
            )
            options = database_config.options or {}
            dataframe_options = {
                key: value
                for key, value in options.items()
                if key in registered_option_names and key not in DATABASE_ONLY_PLATFORM_OPTIONS
            }
            return get_adapter(
                database_config.type,
                mode="dataframe",
                deployment=options.get(DEPLOYMENT_SELECTOR_OPTION),
                working_dir=output_root,
                verbose=self._verbosity.verbose if self._verbosity else False,
                very_verbose=self._verbosity.very_verbose if self._verbosity else False,
                tuning_config=opts.get("df_tuning_config"),
                execution_engine=getattr(database_config, "execution_engine", None) or "default",
                **dataframe_options,
            )
        adapter = get_platform_adapter(database_config.type, **(platform_cfg or {}))
        if adapter and benchmark:
            adapter.benchmark_instance = benchmark
            adapter.scale_factor = config.scale_factor
        return adapter

    def _prepare_run_config(self, config: BenchmarkConfig, database_config) -> RunConfig:
        tuning_config = None
        if config.options:
            tuning_config = config.options.get("unified_tuning_configuration")

        database_path = self.directory_manager.get_database_path(
            config.name,
            config.scale_factor,
            database_config.type,
            tuning_config=tuning_config,
        )

        return resolve_run_config(config, database_path=database_path, verbosity=self._verbosity)

    def _should_offer_credential_setup(self, database_config, error: Exception) -> bool:
        if not database_config:
            return False

        platform = database_config.type.lower()

        cloud_platforms = ["snowflake", "bigquery", "databricks", "redshift", "singlestore"]
        if platform not in cloud_platforms:
            return False

        error_msg = str(error).lower()
        credential_keywords = [
            "configuration requires",
            "missing credentials",
            "credentials not found",
            "authentication required",
            "requires account",
            "requires username",
            "requires password",
            "no credentials",
        ]

        return any(keyword in error_msg for keyword in credential_keywords)

    def _offer_and_run_credential_setup(self, platform: str) -> bool:
        from rich.prompt import Confirm

        from benchbox.cli.commands.setup import run_platform_credential_setup

        self.console.print(f"\n[yellow]⚠️  {platform.capitalize()} credentials not found[/yellow]")
        self.console.print(f"\nTo use {platform.capitalize()}, you need to configure credentials.")
        setup_hint = f"\n[dim]To set up, run: benchbox setup --platform {platform}[/dim]"

        if self._non_interactive:
            self.console.print(setup_hint)
            return False

        try:
            wants_setup = Confirm.ask("\n🔧 Would you like to set up credentials now?", default=True)
        except EOFError:
            self.console.print("[yellow]No terminal to answer on; skipping credential setup[/yellow]")
            self.console.print(setup_hint)
            return False

        if not wants_setup:
            self.console.print("[yellow]Skipping credential setup[/yellow]")
            self.console.print(setup_hint)
            return False

        success = run_platform_credential_setup(platform, self.console, show_welcome=True)

        if success:
            self.console.print("\n[green]✅ Credentials configured! Continuing with benchmark...[/green]\n")
            return True
        else:
            self.console.print("\n[red]❌ Credential setup failed[/red]")
            return False
