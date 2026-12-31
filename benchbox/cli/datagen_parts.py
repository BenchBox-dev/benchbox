from __future__ import annotations

import sys
from pathlib import Path

import click
from click.core import ParameterSource
from rich.markup import escape

from benchbox.cli.benchmark_hooks import BenchmarkOptionError
from benchbox.cli.composite_params import CompressionConfig, TableFormatConfig
from benchbox.cli.exit_codes import ExitCode
from benchbox.cli.run_platform_resolution import (
    _organized_codec,
    env_disables_compression,
    normalize_benchmark_name,
    parse_benchmark_options,
)
from benchbox.cli.shared import console
from benchbox.core.native_parts import PartUsageError, generate_part_slice, parse_part_spec
from benchbox.utils.cloud_storage import is_cloud_path
from benchbox.utils.datagen_backend import DatagenBackendError
from benchbox.utils.output_path import normalize_output_root
from benchbox.utils.path_utils import (
    DATASET_LAYOUT_SUFFIX,
    dataset_format_path,
    dataset_format_refusal,
    dataset_path_format,
)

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
        table_format, output = params.get("table_format"), params.get("output")
        _refuse_unsupported_request(params["phases"], params.get("dry_run"), table_format)
        if not params.get("benchmark"):
            raise PartUsageError("--datagen-part requires --benchmark")
        if not output:
            raise PartUsageError("--datagen-part requires --output: every node writes into the same part-set directory")
        if is_cloud_path(output):
            raise PartUsageError(f"--datagen-part writes to a local or shared directory, not to {output}")
        benchmark, scale = normalize_benchmark_name(params["benchmark"]), params["scale"]
        codec, level = _requested_codec(table_format, params.get("compression"))
        directory = Path(str(normalize_output_root(output, benchmark, scale)))
        requested = table_format.format if table_format is not None else None
        stored = dataset_path_format(directory)
        if stored and (requested is None or stored.endswith(DATASET_LAYOUT_SUFFIX)):
            raise PartUsageError(dataset_format_refusal(directory, stored, "--format"))
        stamp = generate_part_slice(
            benchmark,
            scale,
            dataset_format_path(directory, requested),
            selection,
            seed=params.get("seed"),
            options=parse_benchmark_options(benchmark, params.get("benchmark_option_pairs") or ()),
            requested_backend=params.get("datagen_backend"),
            table_format=table_format.format if table_format is not None else None,
            compression=codec,
            compression_level=level,
        )
    except (BenchmarkOptionError, DatagenBackendError, OSError, RuntimeError) as exc:
        console.print(f"[red]❌ {escape(str(exc))}[/red]")
        sys.exit(ExitCode.USAGE if isinstance(exc, (BenchmarkOptionError, PartUsageError)) else ExitCode.ERROR)
    console.print(f"Wrote part {selection.label} of {selection.parts} into {stamp.parent}")


def _requested_codec(
    table_format: TableFormatConfig | None, compression: CompressionConfig | None
) -> tuple[str | None, int | None]:
    if table_format is not None:
        return _organized_codec(table_format, compression) or table_format.compression, None
    if compression is None or not compression.enabled or env_disables_compression():
        return None, None
    return compression.type, compression.level


def _refuse_unsupported_request(phases: str, dry_run: str | None, table_format: TableFormatConfig | None) -> None:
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
