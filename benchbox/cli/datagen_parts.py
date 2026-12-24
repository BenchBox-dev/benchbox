from __future__ import annotations

import sys
from collections.abc import Sequence
from pathlib import Path

import click
from click.core import ParameterSource
from rich.markup import escape

from benchbox.cli.composite_params import CompressionConfig, TableFormatConfig
from benchbox.cli.exit_codes import ExitCode
from benchbox.cli.run_platform_resolution import normalize_benchmark_name
from benchbox.cli.shared import console
from benchbox.core.native_parts import PartSelection, PartUsageError, generate_part_slice, parse_part_spec
from benchbox.utils.cloud_storage import is_cloud_path
from benchbox.utils.datagen_backend import DatagenBackendError
from benchbox.utils.output_path import normalize_output_root

PART_MODE_OPTIONS = frozenset(
    {
        "datagen_part",
        "benchmark",
        "scale",
        "output",
        "output_dir",
        "phases",
        "seed",
        "datagen_backend",
        "verbose",
        "quiet",
        "non_interactive",
        "no_progress",
        "compression",
        "benchmark_option_pairs",
        "data_format",
        "table_format",
        "verify_parts",
    }
)
UNSET_SOURCES = (None, ParameterSource.DEFAULT, ParameterSource.DEFAULT_MAP)


def refuse_unsupported_options(ctx: click.Context) -> None:
    flags = [
        param.opts[0] if param.opts else f"--{param.name}"
        for param in ctx.command.params
        if param.name not in PART_MODE_OPTIONS and ctx.get_parameter_source(param.name) not in UNSET_SOURCES
    ]
    if flags:
        raise PartUsageError(
            f"{', '.join(sorted(flags))} not supported with --datagen-part: part mode does not support "
            f"{'it' if len(flags) == 1 else 'them'} yet"
        )


def run_requested_part(ctx: click.Context) -> None:
    params = ctx.params
    try:
        refuse_unsupported_options(ctx)
        selection = parse_part_spec(params["datagen_part"])
        _refuse_unsupported_request(
            params["phases"],
            params.get("dry_run"),
            params.get("table_format"),
            params.get("compression"),
            params.get("benchmark_option_pairs") or (),
        )
        benchmark = params.get("benchmark")
        generate_requested_part(
            selection,
            benchmark=normalize_benchmark_name(benchmark) if benchmark else None,
            scale=params["scale"],
            output=params.get("output"),
            seed=params.get("seed"),
            datagen_backend=params.get("datagen_backend"),
            table_format=params.get("table_format"),
            compression=params.get("compression"),
        )
    except (DatagenBackendError, OSError, RuntimeError) as exc:
        console.print(f"[red]❌ {escape(str(exc))}[/red]")
        sys.exit(ExitCode.USAGE if isinstance(exc, PartUsageError) else ExitCode.ERROR)


def _table_codec(table_format: TableFormatConfig, compression: CompressionConfig | None) -> str:
    if compression is None:
        return table_format.compression
    if compression.level is not None:
        raise PartUsageError("--compression takes no level with --datagen-part table formats")
    if table_format.compression_explicit and compression.type != table_format.compression:
        raise PartUsageError(
            f"Conflicting codecs: --table-format asks for {table_format.compression}, --compression for {compression.type}"
        )
    return compression.type


def _refuse_unsupported_request(
    phases: str,
    dry_run: str | None,
    table_format: TableFormatConfig | None,
    compression: CompressionConfig | None,
    benchmark_options: Sequence[tuple[str, str]],
) -> None:
    requested = {phase.strip() for phase in phases.split(",") if phase.strip()}
    if requested != {"generate"}:
        raise PartUsageError(
            f"--datagen-part only generates data; got --phases {phases}. "
            "Generate every part first, run `benchbox datagen --verify-parts DIR`, then load the directory."
        )
    if dry_run:
        raise PartUsageError("--datagen-part cannot be combined with --dry-run")
    if table_format is not None and table_format.partition_cols:
        raise PartUsageError("--datagen-part cannot partition tables; generate the full organized table instead")
    if table_format is None and compression is not None and getattr(compression, "enabled", True):
        raise PartUsageError("--compression is not supported with --datagen-part: part mode does not support it yet")
    if benchmark_options:
        names = ", ".join(sorted(name for name, _ in benchmark_options))
        raise PartUsageError(
            f"--benchmark-option {names} is not supported with --datagen-part: part mode does not support it yet"
        )


def generate_requested_part(
    selection: PartSelection,
    *,
    benchmark: str | None,
    scale: float,
    output: str | None,
    seed: int | None,
    datagen_backend: str | None,
    table_format: TableFormatConfig | None = None,
    compression: CompressionConfig | None = None,
) -> Path:
    if not benchmark:
        raise PartUsageError("--datagen-part requires --benchmark")
    if not output:
        raise PartUsageError("--datagen-part requires --output: every node writes into the same part-set directory")
    if is_cloud_path(output):
        raise PartUsageError(f"--datagen-part writes to a local or shared directory, not to {output}")
    stamp = generate_part_slice(
        benchmark,
        scale,
        Path(str(normalize_output_root(output, benchmark, scale))),
        selection,
        seed=seed,
        requested_backend=datagen_backend,
        table_format=table_format.format if table_format is not None else None,
        compression=_table_codec(table_format, compression) if table_format is not None else None,
    )
    console.print(f"Wrote part {selection.label} of {selection.parts} into {stamp.parent}")
    return stamp
