from __future__ import annotations

import contextlib
import importlib.util
import logging
import os
import types
from collections.abc import Iterable
from typing import Any

import click
from rich.markup import escape

from benchbox.cli.benchmark_hooks import BenchmarkHookRegistry, BenchmarkOptionError
from benchbox.cli.composite_params import CompressionConfig, TableFormatConfig
from benchbox.cli.platform import (
    get_platform_alias_mode,
    normalize_platform_name,
    resolve_platform_selector,
)
from benchbox.cli.platform_hooks import PlatformHookRegistry, PlatformOptionError
from benchbox.cli.shared import console, set_quiet_output
from benchbox.cli.tpcdi_inputs import resolve_tpcdi_input_layout
from benchbox.cli.verbose_logging import setup_verbose_logging
from benchbox.core.benchmark_loader import get_core_benchmark_class
from benchbox.core.benchmark_registry import (
    get_benchmark_default_scale,
    get_presort_table_configs,
    presort_capable_benchmarks,
)
from benchbox.core.constants import NO_COMPRESSION_ENV_VAR, SQL_ONLY_PLATFORM_OPTIONS
from benchbox.core.data_organization.config import parse_file_layout
from benchbox.core.execution_engine import UnsupportedExecutionEngineError, resolve_requested
from benchbox.core.platform_config import adapter_capability
from benchbox.core.platform_manifest import DEFAULT_EXECUTION_ENGINE
from benchbox.core.platform_registry import PlatformRegistry
from benchbox.platforms import is_dataframe_platform, list_available_dataframe_platforms
from benchbox.platforms.adapter_factory import _reject_removed_platform
from benchbox.utils.compression import DEFAULT_OUTPUT_COMPRESSION_TYPE
from benchbox.utils.datagen_backend import PARQUET_CODECS
from benchbox.utils.hive_paths import HIVE_PARQUET_PLATFORMS, supports_hive_parquet
from benchbox.utils.native_datagen import OPEN_TABLE_FORMATS, native_output_request

SUITES_WITHOUT_OPEN_TABLE_GENERATION = frozenset({"semi_structured", "transaction_primitives", "write_primitives"})

BENCHMARK_ALIASES: dict[str, str] = {
    "tpc-h": "tpch",
    "tpc_h": "tpch",
    "tpc-ds": "tpcds",
    "tpc_ds": "tpcds",
    "tpcdsobt": "tpcds_obt",
    "tpcds-obt": "tpcds_obt",
    "tpc-ds-obt": "tpcds_obt",
    "tpc-ds_obt": "tpcds_obt",
    "tpc_ds_obt": "tpcds_obt",
    "star-schema": "ssb",
    "starschema": "ssb",
    "star_schema": "ssb",
    "star-schema-benchmark": "ssb",
}


def normalize_benchmark_name(name: str) -> str:
    normalized = name.lower()
    return BENCHMARK_ALIASES.get(normalized, normalized)


def parse_benchmark_options(benchmark: str, pairs: Iterable[tuple[str, str]]) -> dict[str, Any]:
    from benchbox.core.benchmark_loader import get_core_benchmark_class

    try:
        get_core_benchmark_class(benchmark)
    except (ValueError, ImportError):
        pass
    return BenchmarkHookRegistry.parse_options(benchmark, pairs)


def env_disables_compression() -> bool:
    return os.getenv(NO_COMPRESSION_ENV_VAR, "").lower() in {"true", "1", "yes", "on"}


def _reject_external_tuned(console: Any, logger: logging.Logger | None, ctx: click.Context) -> None:
    console.print("[red]❌ Error: --table-mode external is incompatible with tuning enabled[/red]")
    console.print("[yellow]Use --table-mode native, or --tuning notuning[/yellow]")
    if logger:
        logger.error("Invalid flag combination: --table-mode external with tuning enabled")
    ctx.exit(1)


def _reject_external_options_in_native_mode(s: types.SimpleNamespace, platform: str, supplied: Iterable[str]) -> None:
    if s.table_mode == "external":
        return
    names = ", ".join(sorted(adapter_capability(platform, "external_only_options").intersection(supplied)))
    if not names:
        return
    console.print(f"[red]❌ Error: {names} can only be used with --table-mode external[/red]")
    console.print("[yellow]Add --table-mode external, or remove the option to run on native tables[/yellow]")
    if s.logger:
        s.logger.error(f"External-only platform options in native mode: {names}")
    s.ctx.exit(1)


def _tuning_arg_is_tuning_bearing(tuning_arg: str | None) -> bool:
    if not tuning_arg:
        return False
    return tuning_arg.strip().lower() != "notuning"


def _apply_dataframe_suffix_mode(s: types.SimpleNamespace) -> None:
    if s.mode is None and s.platform:
        s.mode = get_platform_alias_mode(s.platform.partition(":")[0])


def _split_deployment_selector(raw: str | None) -> tuple[str | None, str | None]:
    if not raw:
        return None, None
    from benchbox.core.deployment import DEPLOYMENT_SELECTOR_PLATFORMS

    key = normalize_platform_name(raw)
    if ":" not in key:
        return key, None
    base, _, suffix = key.partition(":")
    try:
        resolved = resolve_platform_selector(key)
    except ValueError:
        return key, None
    if resolved != normalize_platform_name(base):
        return resolved, None
    if resolved not in DEPLOYMENT_SELECTOR_PLATFORMS:
        return key, None
    return resolved, suffix


def _apply_deployment_selector_option(s: types.SimpleNamespace) -> None:
    from benchbox.core.deployment import DEPLOYMENT_SELECTOR_PLATFORMS, normalize_deployment_value

    base = s.platform_key or ""
    selector = getattr(s, "deployment_selector", None)
    if base in DEPLOYMENT_SELECTOR_PLATFORMS and selector is not None:
        s.deployment_selector = normalize_deployment_value(base, selector)


def _apply_gateway_option(s: types.SimpleNamespace) -> None:
    gateway = getattr(s, "gateway", None)
    if not gateway and hasattr(s, "parsed_platform_options"):
        gateway = s.parsed_platform_options.get("gateway")
    if not gateway:
        return
    from benchbox.core.gateway import (
        GatewayConfigurationError,
        UnsupportedGatewayError,
        resolve_requested_gateway,
    )

    try:
        if not s.platform_key:
            raise GatewayConfigurationError("--gateway requires --platform")
        s.gateway = resolve_requested_gateway(s.platform_key, gateway)
    except (UnsupportedGatewayError, GatewayConfigurationError) as exc:
        console.print(f"[red]❌ {exc}[/red]")
        if s.logger:
            s.logger.error(f"Gateway option error: {exc}")
        s.ctx.exit(1)


def _refuse_sql_only_options_in_dataframe_mode(s: types.SimpleNamespace) -> None:
    unused = SQL_ONLY_PLATFORM_OPTIONS.get(s.platform_key or "", frozenset()).intersection(
        getattr(s, "explicit_platform_option_keys", ())
    )
    if s.resolved_mode != "dataframe" or not unused:
        return
    message = (
        f"--platform-option {', '.join(sorted(unused))} applies to SQL mode only; "
        f"{s.platform_key} DataFrame mode does not use it. Remove it, or run with --mode sql."
    )
    console.print(f"[red]❌ {message}[/red]")
    if s.logger:
        s.logger.error(message)
    s.ctx.exit(1)


def _parse_plat_bench_options(s: types.SimpleNamespace) -> None:
    s.logger, s.verbosity_settings = setup_verbose_logging(s.verbose, quiet=bool(s.quiet))
    set_quiet_output(s.verbosity_settings.quiet)
    s.ctx.obj["verbosity"] = s.verbosity_settings
    s.verbosity_payload = s.verbosity_settings.to_config()

    _apply_dataframe_suffix_mode(s)
    s.platform_key, s.deployment_selector = _split_deployment_selector(s.platform)
    s.benchmark = normalize_benchmark_name(s.benchmark) if s.benchmark else None
    s.table_mode = (s.table_mode or "native").lower()
    s.table_mode_cli_supplied = False
    if hasattr(s.ctx, "get_parameter_source"):
        try:
            s.table_mode_cli_supplied = (
                s.ctx.get_parameter_source("table_mode") == click.core.ParameterSource.COMMANDLINE
            )
        except Exception:
            s.table_mode_cli_supplied = False

    if s.platform_option_pairs and not s.platform_key:
        console.print("[red]❌ Platform options require a --platform selection[/red]")
        s.ctx.exit(1)

    s.parsed_platform_options = {}
    s.explicit_platform_option_keys = frozenset()
    if s.platform_key:
        try:
            s.parsed_platform_options = PlatformHookRegistry.parse_options(s.platform_key, s.platform_option_pairs)
            s.explicit_platform_option_keys = PlatformHookRegistry.supplied_option_keys(
                s.platform_key, s.platform_option_pairs
            )
        except PlatformOptionError as exc:
            console.print(f"[red]❌ {exc}[/red]")
            if s.logger:
                s.logger.error(f"Platform option error: {exc}")
            s.ctx.exit(1)
    _apply_deployment_selector_option(s)
    _apply_gateway_option(s)

    if s.benchmark_option_pairs and not s.benchmark:
        console.print("[red]❌ Benchmark options require a --benchmark selection[/red]")
        s.ctx.exit(1)

    s.parsed_benchmark_options = {}
    if s.benchmark and s.benchmark_option_pairs:
        try:
            s.parsed_benchmark_options = parse_benchmark_options(s.benchmark, s.benchmark_option_pairs)
        except BenchmarkOptionError as exc:
            console.print(f"[red]❌ {exc}[/red]")
            if s.logger:
                s.logger.error(f"Benchmark option error: {exc}")
            s.ctx.exit(1)

    if s.logger:
        s.logger.debug("Starting BenchBox CLI run command")
        s.logger.debug(
            f"Arguments: platform={s.platform}, benchmark={s.benchmark}, scale={s.scale}, verbose={s.verbose}"
        )

    if s.table_mode == "external" and _tuning_arg_is_tuning_bearing(s.tuning):
        _reject_external_tuned(console, s.logger, s.ctx)
    if s.explicit_platform_option_keys and (s.benchmark or s.table_mode_cli_supplied):
        _reject_external_options_in_native_mode(s, s.platform_key, s.explicit_platform_option_keys)


def _apply_benchmark_default_scale(s: types.SimpleNamespace) -> None:
    if not s.benchmark:
        return

    s.benchmark = normalize_benchmark_name(s.benchmark)
    if not hasattr(s.ctx, "get_parameter_source"):
        return

    try:
        scale_source = s.ctx.get_parameter_source("scale")
    except Exception:
        return

    if scale_source == click.core.ParameterSource.DEFAULT:
        s.scale = get_benchmark_default_scale(s.benchmark, fallback=s.scale)


def _platform_option_sources_for_state(s: types.SimpleNamespace) -> dict[str, str]:
    if not s.platform_key or not s.parsed_platform_options:
        return {}

    explicit_keys = PlatformHookRegistry.supplied_option_keys(s.platform_key, s.platform_option_pairs or ())
    defaults = PlatformHookRegistry.get_default_options(s.platform_key)
    sources: dict[str, str] = {}
    for key in s.parsed_platform_options:
        if key in explicit_keys:
            sources[key] = "cli_option"
        elif key in defaults:
            sources[key] = "registered_default"
        else:
            sources[key] = "requested"
    return sources


def _platform_option_config_entries(s: types.SimpleNamespace) -> dict[str, Any]:
    if not s.parsed_platform_options:
        return {}
    entries: dict[str, Any] = {"platform_options": dict(s.parsed_platform_options)}
    sources = _platform_option_sources_for_state(s)
    if sources:
        entries["platform_option_sources"] = sources
    return entries


def _check_platforms_status(s: types.SimpleNamespace) -> None:
    if not s.check_platforms:
        return
    console.print("\n[bold cyan]Checking Platform Status...[/bold cyan]")
    enabled_platforms = s.platform_manager.get_enabled_platforms()
    if not enabled_platforms:
        console.print("[red]❌ No platforms are enabled![/red]")
        console.print("Run [cyan]benchbox platforms setup[/cyan] to configure platforms.")
        s.ctx.exit(1)

    all_good = True
    for platform_name in enabled_platforms:
        if s.platform_manager.is_platform_available(platform_name):
            console.print(f"[green]✅ {platform_name}: Ready[/green]")
        else:
            console.print(f"[red]❌ {platform_name}: Missing dependencies[/red]")
            all_good = False

    if not all_good:
        console.print(
            "\n[red]Some platforms need attention. Run [cyan]benchbox platforms status[/cyan] for details.[/red]"
        )
        s.ctx.exit(1)
    else:
        console.print("[green]All enabled platforms are ready![/green]")


def _validate_not_removed_platform(s: types.SimpleNamespace) -> bool:
    raw_platform = getattr(s, "platform", None)
    for candidate in (raw_platform, getattr(s, "platform_key", None)):
        if not candidate:
            continue
        try:
            _reject_removed_platform(candidate)
        except ValueError as exc:
            console.print(f"[red]❌ {exc}[/red]")
            if s.logger:
                s.logger.error(str(exc))
            if hasattr(s, "ctx") and s.ctx is not None and hasattr(s.ctx, "exit"):
                s.ctx.exit(1)
                return False
            raise
    return True


def _resolve_execution_engine(s: types.SimpleNamespace, platform_key: str) -> None:
    requested = getattr(s, "execution_engine", None) or DEFAULT_EXECUTION_ENGINE
    try:
        s.resolved_execution_engine = resolve_requested(platform_key, requested)
    except UnsupportedExecutionEngineError as exc:
        console.print(f"[red]❌ {exc}[/red]")
        if s.logger:
            s.logger.error(str(exc))
        s.ctx.exit(1)


def _resolve_platform_mode(s: types.SimpleNamespace) -> None:
    s.resolved_mode = None
    s.resolved_execution_engine = getattr(s, "execution_engine", None) or DEFAULT_EXECUTION_ENGINE
    if not _validate_not_removed_platform(s):
        return
    if not s.platform_key:
        return

    try:
        platform_key = resolve_platform_selector(s.platform_key)
    except ValueError as exc:
        console.print(f"[red]❌ {escape(str(exc))}[/red]")
        if s.logger:
            s.logger.error(str(exc))
        s.ctx.exit(1)
        return

    caps = PlatformRegistry.get_platform_capabilities(platform_key)
    if caps is None:
        is_df_platform_legacy = is_dataframe_platform(platform_key)
        is_df_available = is_df_platform_legacy and list_available_dataframe_platforms([platform_key]).get(
            platform_key, False
        )
        if not is_df_available and not s.dry_run:
            from benchbox.utils.dependencies import get_install_command

            console.print(f"[red]❌ Platform '{platform_key}' is not available (missing dependencies)[/red]")
            install_cmd = get_install_command(platform_key)
            console.print(f"Run [cyan]{escape(install_cmd)}[/cyan] to install dependencies.")
            s.ctx.exit(1)
        s.resolved_mode = "dataframe"
    else:
        if s.mode is not None:
            if not PlatformRegistry.supports_mode(platform_key, s.mode):
                supported_modes = []
                if caps.supports_sql:
                    supported_modes.append("sql")
                if caps.supports_dataframe:
                    supported_modes.append("dataframe")
                console.print(f"[red]❌ Platform '{platform_key}' does not support {s.mode} mode[/red]")
                console.print(f"[yellow]Supported modes: {', '.join(supported_modes)}[/yellow]")
                if s.logger:
                    s.logger.error(f"Platform {platform_key} does not support mode: {s.mode}")
                s.ctx.exit(1)
            s.resolved_mode = s.mode
        else:
            s.resolved_mode = caps.default_mode

        if s.resolved_mode == "sql":
            if platform_key == "polars":
                is_available = importlib.util.find_spec("polars") is not None
            else:
                is_available = s.platform_manager.is_platform_available(platform_key)
        else:
            is_available = caps.supports_dataframe
            if is_available and platform_key in ["polars", "pandas", "cudf", "dask"]:
                legacy_key = f"{platform_key}-df"
                df_platforms = list_available_dataframe_platforms([legacy_key, platform_key])
                is_available = df_platforms.get(legacy_key, df_platforms.get(platform_key, False))

        if not is_available and not s.dry_run:
            from benchbox.utils.dependencies import get_install_command

            console.print(f"[red]❌ Platform '{platform_key}' is not available (missing dependencies)[/red]")
            install_cmd = get_install_command(platform_key)
            console.print(f"Run [cyan]{escape(install_cmd)}[/cyan] to install dependencies.")
            s.ctx.exit(1)

    if s.logger and s.resolved_mode:
        s.logger.debug(f"Resolved execution mode for {platform_key}: {s.resolved_mode}")
    _resolve_execution_engine(s, platform_key)
    _refuse_sql_only_options_in_dataframe_mode(s)


def _vector_search_refusal(s: types.SimpleNamespace, platform: str) -> str | None:
    from benchbox.core.run_service import RunRefusedError, require_vector_search_route

    try:
        require_vector_search_route(
            platform, getattr(s, "resolved_mode", None), table_mode=getattr(s, "table_mode", None)
        )
    except RunRefusedError as exc:
        return str(exc)
    return None


def _check_benchmark_platform_compatibility(s: types.SimpleNamespace) -> None:
    if not s.platform_key or not s.benchmark:
        return

    try:
        gated_platform = resolve_platform_selector(s.platform_key)
    except ValueError:
        gated_platform = s.platform_key

    block_reason = PlatformRegistry.get_benchmark_block_reason(gated_platform, s.benchmark)

    if block_reason is None and s.benchmark == "vector_search":
        block_reason = _vector_search_refusal(s, gated_platform)

    if block_reason is None:
        return

    console.print(f"[red]❌ Benchmark '{s.benchmark}' is not compatible with platform '{s.platform_key}'[/red]")
    console.print(f"[yellow]{block_reason}[/yellow]")
    if s.logger:
        s.logger.error(f"Benchmark '{s.benchmark}' is incompatible with platform '{s.platform_key}': {block_reason}")
    s.ctx.exit(1)


def _interactive_resolve_mode_for_selected_platform(s: types.SimpleNamespace) -> None:
    ctx = s.ctx
    platform_type = s.database_config.type
    caps = PlatformRegistry.get_platform_capabilities(platform_type)
    if caps is not None:
        if s.mode is not None:
            if not PlatformRegistry.supports_mode(platform_type, s.mode):
                supported_modes = []
                if caps.supports_sql:
                    supported_modes.append("sql")
                if caps.supports_dataframe:
                    supported_modes.append("dataframe")
                console.print(f"[red]❌ Platform '{platform_type}' does not support {s.mode} mode[/red]")
                console.print(f"[yellow]Supported modes: {', '.join(supported_modes)}[/yellow]")
                ctx.exit(1)
            s.resolved_mode = s.mode
            s.database_config.execution_mode = s.resolved_mode
        elif hasattr(s.database_config, "execution_mode") and s.database_config.execution_mode in ("sql", "dataframe"):
            s.resolved_mode = s.database_config.execution_mode
        else:
            s.resolved_mode = caps.default_mode
            s.database_config.execution_mode = s.resolved_mode
    else:
        s.resolved_mode = s.mode if s.mode is not None else "sql"
        s.database_config.execution_mode = s.resolved_mode


_DATABASE_INGESTION_METHODS = {"ctas", "vacuum_sort", "liquid_clustering"}
_FILE_CLUSTERING_METHODS = {"z_order", "hilbert"}
_DATABASE_CLUSTERING_PLATFORMS = {"timescaledb"}
_SORT_DIRECTIONS = ("asc", "desc")


def _normalized_sort_direction(table_name: str, column: Any) -> str:
    direction = str(column.sort_order).strip().lower()
    if direction not in _SORT_DIRECTIONS:
        raise ValueError(
            f"Invalid sort direction '{column.sort_order}' for {table_name}.{column.name}; "
            f"expected one of {', '.join(_SORT_DIRECTIONS)}"
        )
    return direction


def _is_database_liquid_clustering(platform_opts: Any) -> bool:
    strategy = str(getattr(platform_opts, "databricks_clustering_strategy", "") or "").lower()
    return strategy in {"liquid_clustering", "liquid_clustering_auto"} or bool(
        getattr(platform_opts, "liquid_clustering_enabled", False)
    )


def _build_data_organization_from_tuning(unified_tuning: Any, platform: str | None = None) -> dict[str, Any] | None:
    if unified_tuning is None:
        return None

    platform_opts = getattr(unified_tuning, "platform_optimizations", None)
    method = str(getattr(platform_opts, "sorted_ingestion_method", "auto") or "auto").strip().lower()
    database_clustering = method in _DATABASE_INGESTION_METHODS or (
        method not in _FILE_CLUSTERING_METHODS
        and (_is_database_liquid_clustering(platform_opts) or platform in _DATABASE_CLUSTERING_PLATFORMS)
    )

    table_configs: dict[str, list[dict[str, str]]] = {}
    table_partition_configs: dict[str, list[str]] = {}
    table_cluster_configs: dict[str, list[str]] = {}

    table_tunings = getattr(unified_tuning, "table_tunings", {}) or {}
    for raw_table_name, table_tuning in table_tunings.items():
        table_name = raw_table_name.casefold()
        if table_name in table_configs or table_name in table_partition_configs or table_name in table_cluster_configs:
            raise ValueError(f"Table '{table_name}' has conflicting tuning entries that differ only by case")
        sorting = sorted(getattr(table_tuning, "sorting", []) or [], key=lambda c: c.order)
        partitioning = sorted(getattr(table_tuning, "partitioning", []) or [], key=lambda c: c.order)
        clustering = sorted(getattr(table_tuning, "clustering", []) or [], key=lambda c: c.order)

        if sorting and clustering and not database_clustering:
            raise ValueError(f"Table '{table_name}' cannot specify both sorting and file clustering")
        if sorting:
            table_configs[table_name] = [
                {"name": c.name, "order": _normalized_sort_direction(table_name, c)} for c in sorting
            ]
        if partitioning:
            table_partition_configs[table_name] = [c.name for c in partitioning]
        if clustering and not database_clustering:
            table_cluster_configs[table_name] = [c.name for c in clustering]

    if not table_configs and not table_partition_configs and not table_cluster_configs:
        return None

    return {
        "table_configs": table_configs,
        "table_partition_configs": table_partition_configs,
        "table_cluster_configs": table_cluster_configs,
        "clustering_method": "z_order" if method == "auto" or method in _DATABASE_INGESTION_METHODS else method,
    }


def _resolve_data_organization_payload(
    benchmark_name: str | None,
    presort: str | None,
    tuning_payload: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if presort not in {"parquet-sorted", "delta-sorted", "iceberg-sorted"}:
        return tuning_payload

    if tuning_payload is not None:
        if presort in {"delta-sorted", "iceberg-sorted"}:
            payload = dict(tuning_payload)
            payload["output_format"] = "delta" if presort == "delta-sorted" else "iceberg"
            return payload
        return tuning_payload

    benchmark_key = (benchmark_name or "").lower()
    output_format_map = {
        "parquet-sorted": "parquet",
        "delta-sorted": "delta",
        "iceberg-sorted": "iceberg",
    }
    output_format = output_format_map[presort]

    table_configs = get_presort_table_configs(benchmark_key) if benchmark_key else None
    if table_configs:
        return {"table_configs": table_configs, "output_format": output_format}

    if benchmark_key:
        supported = ", ".join(sorted(presort_capable_benchmarks()))
        raise ValueError(f"--presort sorted modes are currently supported for {supported} benchmarks")
    return tuning_payload


def _sorts_led_by_partition_hints(
    payload: dict[str, Any], file_partitions: dict[str, list[str]]
) -> dict[str, list[dict[str, str]]]:
    table_configs = dict(payload.get("table_configs", {}))
    for table, columns in payload.get("table_partition_configs", {}).items():
        in_path = {column.casefold() for column in file_partitions.get(table, ())}
        hints = {column.casefold(): column for column in columns if column.casefold() not in in_path}
        if hints:
            table_configs[table] = [{"name": column, "order": "asc"} for column in hints.values()] + [
                column for column in table_configs.get(table, []) if column["name"].casefold() not in hints
            ]
    return table_configs


def _resolve_input_layout(s: types.SimpleNamespace, compression_disabled: bool) -> dict[str, Any] | None:
    platform = resolve_platform_selector(s.platform_key) if s.platform_key else None
    tuning = _build_data_organization_from_tuning(s.loaded_unified_config, platform)
    s.table_format_compression = _resolve_table_format_compression(s)
    if str(s.benchmark or "").lower() == "tpcdi":
        layout = resolve_tpcdi_input_layout(s, tuning, compression_disabled)
        s.table_format_compression = None
        return layout
    layout = _apply_file_layout(
        _resolve_data_organization_payload(s.benchmark, s.presort, tuning),
        getattr(s, "file_layout", None),
        platform,
        _requested_layout_output(s.table_format_value, s.table_format_compression, s.presort),
    )
    if layout is not None and not (s.table_format_value is None and layout.keys() == {"parts"}):
        codec = _organized_codec(s.table_format, _requested_table_compression(s))
        if codec is not None:
            layout["compression"] = s.table_format_compression = codec
    elif s.table_format_value is None:
        s.table_format_compression = _requested_default_codec(s)
    if s.table_format_value in ("vortex", "text"):
        s.table_format_compression = None
    return layout


def _requested_default_codec(s: types.SimpleNamespace) -> str | None:
    requested = _requested_table_compression(s)
    return requested.type if requested is not None and requested.type in PARQUET_CODECS else None


def _requested_layout_output(table_format: str | None, codec: str | None, presort: str | None) -> dict[str, Any]:
    if table_format in (None, "text"):
        return {}
    presort_format = (presort or "").removesuffix("-sorted")
    if presort_format in {"parquet", "delta", "iceberg"} and presort_format != table_format:
        raise ValueError(
            f"--presort {presort} writes {presort_format} files but --table-format asks for {table_format}; "
            "name the same format in both"
        )
    return {"output_format": table_format, "compression": codec}


def _with_layout_output(payload: dict[str, Any], output: dict[str, Any]) -> dict[str, Any]:
    if output.get("output_format") == "vortex":
        raise ValueError(
            "Vortex files cannot be sorted, clustered or partitioned during generation; "
            "use --table-format parquet, delta or iceberg, or remove the file layout"
        )
    return {**payload, **output}


def _apply_file_layout(
    payload: dict[str, Any] | None,
    file_layout: str | None,
    platform: str | None,
    output: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if file_layout is None:
        return payload and _with_layout_output(payload, output or {})
    settings = parse_file_layout(file_layout)
    partitions = settings.get("table_partition_configs", {})
    if settings.keys() & {"table_configs", "table_cluster_configs"}:
        raise ValueError(
            "--file-layout sort= and cluster= apply to the tpcdi source files only; "
            "other benchmarks sort through --presort or a tuning file"
        )
    if payload is None and not partitions and (output or {}).get("output_format") not in (None, "parquet"):
        raise ValueError("--file-layout parts=N alone requires native delimited or plain Parquet output")
    merged = {**_with_layout_output(payload or {}, output or {}), **settings}
    if partitions:
        merged["table_configs"] = _sorts_led_by_partition_hints(payload or {}, partitions)
        if merged.get("output_format", "parquet") == "parquet" and not supports_hive_parquet(platform):
            raise ValueError(
                f"{platform} cannot load Hive-partitioned Parquet; use one of "
                f"{', '.join(sorted(HIVE_PARQUET_PLATFORMS))}, or add --presort delta-sorted or iceberg-sorted"
            )
    return merged


def _writes_tables_directly(s: types.SimpleNamespace) -> bool:
    if s.table_format is None:
        return False
    if s.benchmark is None:
        return s.table_format.format == "parquet"
    options = {
        "table_format": s.table_format.format,
        "table_format_partition_cols": s.table_format.partition_cols,
        "datagen_backend": s.datagen_backend,
    }
    return native_output_request(normalize_benchmark_name(s.benchmark), options, scale_factor=s.scale) is not None


def _explicit_parquet_codec(table_format: Any, compression: Any) -> str | None:
    cli_codec = compression.type if compression is not None else None
    named = table_format.compression if table_format is not None and table_format.compression_explicit else None
    explicit = {codec for codec in (named, cli_codec) if codec}
    supported = ", ".join(PARQUET_CODECS)
    if len(explicit) > 1:
        raise click.BadParameter(
            f"Conflicting Parquet codecs {sorted(explicit)}; choose one of: {supported}", param_hint="--compression"
        )
    codec = next(iter(explicit), None)
    if codec is not None and codec not in PARQUET_CODECS:
        raise click.BadParameter(
            f"Parquet compression '{codec}' is not supported; supported Parquet codecs: {supported}",
            param_hint="--compression",
        )
    return codec


def _compression_level_refusal() -> click.BadParameter:
    return click.BadParameter(
        f"Parquet codecs ({', '.join(PARQUET_CODECS)}) take no compression level", param_hint="--compression"
    )


def _organized_codec(table_format: Any, compression: Any) -> str | None:
    codec = _explicit_parquet_codec(table_format, compression)
    if compression is not None and compression.level is not None:
        raise _compression_level_refusal()
    return codec


def refuse_unwritable_table_format(s: types.SimpleNamespace) -> None:
    if s.table_format is None or s.phases_to_run != ["generate"]:
        return
    table_format = s.table_format.format
    if s.benchmark in SUITES_WITHOUT_OPEN_TABLE_GENERATION and table_format in OPEN_TABLE_FORMATS:
        raise click.BadParameter(
            f"{s.benchmark} cannot generate {table_format} tables; choose parquet or omit the format",
            param_hint="table format",
        )


def _refuse_parquet_codec_for_delimited_files(s: types.SimpleNamespace) -> None:
    codec = s.requested_compression.type if s.requested_compression is not None else None
    writes_parquet = s.table_format is not None and s.table_format.format == "parquet"
    if codec in {"snappy", "bzip2", "xz"} and not writes_parquet and not _writes_tables_directly(s):
        raise click.BadParameter(
            f"Invalid compression type '{codec}'. Valid types: zstd, gzip, none", param_hint="--compression"
        )


def _writes_parquet_output(s: types.SimpleNamespace) -> bool:
    if not s.benchmark:
        return False
    with contextlib.suppress(ValueError, ImportError):
        get_core_benchmark_class(s.benchmark)
    spec = BenchmarkHookRegistry.list_option_specs(s.benchmark).get("output_format")
    chosen = s.parsed_benchmark_options.get("output_format", spec.default if spec else None)
    return str(chosen or "").lower() == "parquet"


def _resolve_file_compression(s: types.SimpleNamespace) -> None:
    if _writes_parquet_output(s):
        if s.table_format is None and s.compression is not None:
            s.table_format = TableFormatConfig()
        if s.table_format is not None and s.table_format.format == "parquet":
            s.compression = None
    if s.compression is not None and s.compression.type == "snappy":
        s.compression = None
    s.comp_config = s.compression or CompressionConfig()
    s.compression_cli_set = s.compression is not None
    s.no_compression = not s.comp_config.enabled
    s.compression_type = s.comp_config.type
    s.compression_level = s.comp_config.level


def _requested_table_compression(s: types.SimpleNamespace) -> Any:
    requested = getattr(s, "requested_compression", None)
    if requested is not None:
        return requested
    saved = getattr(s, "saved_table_codec", None)
    if saved is None or (s.table_format is not None and s.table_format.compression_explicit):
        return None
    return CompressionConfig(type=saved, enabled=saved != "none")


def _requested_table_codec(s: types.SimpleNamespace) -> str | None:
    requested = _requested_table_compression(s)
    if requested is not None:
        return requested.type if requested.type in PARQUET_CODECS else None
    table_format = getattr(s, "table_format", None)
    return table_format.compression if table_format is not None and table_format.compression_explicit else None


def _format_choice_option_entries(s: types.SimpleNamespace) -> dict[str, Any]:
    entries: dict[str, Any] = {}
    if getattr(s, "requested_compression", None) is not None:
        entries["compression_typed"] = True
    if s.test_execution_type == "data_only" and s.platform_key:
        entries["format_target"] = {
            "platform": s.platform_key,
            "mode": s.resolved_mode,
            "options": dict(s.parsed_platform_options),
        }
    return entries


def _table_format_option_entries(s: types.SimpleNamespace) -> dict[str, Any]:
    entries = {"table_format": s.table_format_value, "table_format_compression": s.table_format_compression}
    return {key: value for key, value in entries.items() if value is not None}


def _resolve_table_format_compression(s: types.SimpleNamespace) -> str:
    table_format = s.table_format
    if table_format is not None and table_format.format == "text":
        return DEFAULT_OUTPUT_COMPRESSION_TYPE
    compression = _requested_table_compression(s)
    direct = _writes_tables_directly(s)
    if not direct and (table_format is None or table_format.format != "parquet"):
        return table_format.compression if table_format else DEFAULT_OUTPUT_COMPRESSION_TYPE
    codec = _explicit_parquet_codec(table_format, compression) or DEFAULT_OUTPUT_COMPRESSION_TYPE
    if direct and compression is not None and compression.level is not None:
        raise _compression_level_refusal()
    return codec
