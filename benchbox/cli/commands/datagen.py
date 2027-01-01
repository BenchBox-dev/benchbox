from __future__ import annotations

import sys
from pathlib import Path

import click
from rich.markup import escape

from benchbox.cli.commands.run import run
from benchbox.cli.composite_params import COMPRESSION, TableFormatConfig
from benchbox.cli.datagen_parts import refuse_unsupported_options
from benchbox.cli.exit_codes import ExitCode
from benchbox.cli.host_lock_optin import host_guarded
from benchbox.cli.run_platform_resolution import _organized_codec, normalize_benchmark_name
from benchbox.cli.shared import console
from benchbox.core.native_parts import require_verified_part_set, verify_part_set
from benchbox.core.run_service import resolve_lifecycle_phases
from benchbox.utils.datagen_backend import DatagenBackendError
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME, load_manifest
from benchbox.utils.native_datagen import OPEN_TABLE_FORMATS
from benchbox.utils.organized_publication import verify_dataset_digests


@click.command(
    "datagen",
    help=(
        "Generate benchmark data without running queries.\n"
        "\n"
        "Standalone data generation command that generates benchmark data files\n"
        "without loading or executing queries. Useful for pre-generating data\n"
        "that can be reused across multiple benchmark runs.\n"
        "\n"
        "This is a convenience wrapper for: benchbox run --phases generate\n"
        "\n"
        "With --datagen-part, generate one slice of a native dataset per node and then\n"
        "check the assembled set with --verify-parts before loading it.\n"
        "\n"
        "\b\n"
        "Examples:\n"
        "    # Generate TPC-H data at scale factor 0.1\n"
        "    benchbox datagen --benchmark tpch --scale 0.1 --output ./data/tpch_0.1\n"
        "\n"
        "\b\n"
        "    # Generate TPC-DS data with specific seed\n"
        "    benchbox datagen --benchmark tpcds --scale 1 --seed 42 --output ./data/tpcds_1\n"
        "\n"
        "\b\n"
        "    # Generate ClickBench data\n"
        "    benchbox datagen --benchmark clickbench --scale 1 --output ./data/clickbench\n"
        "\n"
        "\b\n"
        "    # Generate with verbose logging\n"
        "    benchbox datagen --benchmark tpch --scale 0.01 --output ./data --verbose\n"
        "\n"
        "\b\n"
        "    # One node writes part 1 and another writes parts 2 through 4\n"
        "    benchbox datagen --benchmark tpch --scale 0.01 --datagen-part 1/4 --output ./data/tpch_sf001\n"
        "    benchbox datagen --benchmark tpch --scale 0.01 --datagen-part 2-4/4 --output ./data/tpch_sf001\n"
        "\n"
        "\b\n"
        "    # After every part is in the directory, verify the set and write its manifest\n"
        "    benchbox datagen --verify-parts ./data/tpch_sf001\n"
        "\n"
        "\b\n"
        "    # Re-hash every file that the directory's manifest records\n"
        "    benchbox datagen --verify-digests ./data/tpch_sf001"
    ),
)
@click.option(
    "--benchmark",
    type=str,
    help="Benchmark name (e.g., tpch, tpcds, clickbench)",
)
@click.option(
    "--scale",
    type=float,
    help="Scale factor for data generation",
)
@click.option(
    "--output",
    "output_dir",
    type=click.Path(),
    help="Output directory for generated data",
)
@click.option(
    "--format",
    "data_format",
    type=click.Choice(["parquet", "csv", "json", "delta", "iceberg"], case_sensitive=False),
    default=None,
    metavar="[parquet|delta|iceberg]",
    help=(
        "Data format: parquet, delta or iceberg (with --datagen-part: delta or iceberg). "
        "Omit for the benchmark's native delimited text; csv and json are refused."
    ),
)
@click.option(
    "--compression",
    "compression",
    type=COMPRESSION,
    default=None,
    metavar="CODEC",
    help=(
        "Parquet codec with --format parquet, delta or iceberg (snappy, gzip, zstd, none; default: zstd); "
        "otherwise delimited compression (zstd, zstd:9, gzip:6, none; default: none). "
        "Delimited --datagen-part output takes zstd or none."
    ),
)
@click.option(
    "--seed",
    type=int,
    help="Random seed for reproducible data generation",
)
@click.option(
    "--verbose",
    "-v",
    is_flag=True,
    help="Enable verbose logging",
)
@click.option(
    "--datagen-backend",
    "datagen_backend",
    type=click.Choice(["legacy", "native"], case_sensitive=False),
    default=None,
    hidden=True,
    help="Data generation backend ('legacy' or 'native'; omit for benchmark default).",
)
@click.option(
    "--timeout",
    "timeout",
    type=click.IntRange(min=0),
    default=None,
    metavar="SECONDS",
    help="Stop data generation after this many seconds (exit code 124). 0 means no limit. Default: no limit.",
)
@click.option(
    "--datagen-part",
    "datagen_part",
    type=str,
    default=None,
    metavar="K/N|A-B/N",
    help=(
        "Generate only part K of N (or the consecutive parts A through B of N) of the native dataset. "
        "Requires --output; combine the parts from every node with --verify-parts."
    ),
)
@click.option(
    "--verify-parts",
    "verify_parts",
    type=click.Path(file_okay=False),
    default=None,
    metavar="DIR",
    help="Check that DIR holds every part of one consistent dataset and write the manifest the load path reads.",
)
@click.option(
    "--verify-digests",
    "verify_digests",
    type=click.Path(file_okay=False),
    default=None,
    metavar="DIR",
    help="Hash every file that DIR's manifest records and fail if any is missing, unstamped or changed.",
)
@click.pass_context
@host_guarded("datagen")
def datagen(
    ctx,
    benchmark,
    scale,
    output_dir,
    data_format,
    compression,
    seed,
    verbose,
    datagen_backend,
    timeout,
    datagen_part,
    verify_parts,
    verify_digests,
):
    if verify_digests is not None:
        _verify_digests(ctx, Path(verify_digests))
        return
    if verify_parts is not None:
        _verify_parts(ctx, Path(verify_parts), datagen_part)
        return
    for name, value in (("--benchmark", benchmark), ("--scale", scale)):
        if value is None:
            raise click.UsageError(f"Missing option '{name}'.")
    if datagen_part is not None:
        try:
            refuse_unsupported_options(ctx)
        except DatagenBackendError as exc:
            console.print(f"[red]❌ {escape(str(exc))}[/red]")
            sys.exit(ExitCode.USAGE)
    if data_format in ("csv", "json"):
        choices = "delta or iceberg" if datagen_part is not None else "parquet, delta or iceberg"
        raise click.UsageError(
            f"--format {data_format} is not supported; omit --format for the benchmark's native delimited text, "
            f"or choose {choices}."
        )
    if datagen_part is None and normalize_benchmark_name(benchmark) == "tpcdi":
        refused = [f"--format {data_format}"] if data_format is not None else []
        if compression is not None and compression.enabled:
            refused.append("--compression")
        if refused:
            raise click.UsageError(
                f"TPC-DI datagen writes only the generator's text files and does not take {' or '.join(refused)}. "
                "To load converted inputs, use 'benchbox run' with --table-format parquet or --compression zstd."
            )

    table_format = TableFormatConfig(format=data_format) if data_format is not None else None
    if data_format in OPEN_TABLE_FORMATS and compression is not None:
        codec = _organized_codec(table_format, compression)
        table_format = TableFormatConfig(format=data_format, compression=codec, compression_explicit=True)
        compression = None

    console.print("[bold blue]Running data generation...[/bold blue]")
    console.print(f"Benchmark: {benchmark}, Scale: {scale}")

    if output_dir:
        console.print(f"Output: {output_dir}")

    _phases = resolve_lifecycle_phases(["generate"])
    assert _phases.generate, "generate phase must be enabled for datagen"

    ctx.invoke(
        run,
        platform=None,
        benchmark=benchmark,
        scale=scale,
        output=output_dir,
        phases="generate",
        queries=None,
        tuning="notuning",
        table_mode="native",
        sorted_ingestion_mode=None,
        sorted_ingestion_method=None,
        dry_run=None,
        force=None,
        verbose=1 if verbose else 0,
        quiet=False,
        non_interactive=True,
        official=False,
        capture_plans=False,
        analyze_plans=None,
        show_plans=False,
        strict_translation=False,
        plan_config=None,
        normalize_plan_literals=False,
        stats_reset=None,
        stats_per_table_timing=False,
        compression=compression,
        table_format=table_format,
        presort=None,
        file_layout=None,
        validation=None,
        platform_option_pairs=(),
        benchmark_option_pairs=(),
        mode=None,
        seed=seed,
        concurrency=None,
        iterations=None,
        no_monitoring=False,
        no_progress=False,
        ignore_memory_warnings=False,
        global_cache=False,
        publish=False,
        publish_target="benchmark_runs/published",
        publish_label="maintainer-run",
        funding=None,
        result_source=None,
        datagen_backend=datagen_backend,
        timeout=timeout,
        datagen_part=datagen_part,
    )


def _verify_parts(ctx: click.Context, directory: Path, datagen_part: str | None) -> None:
    for name in ("benchmark", "scale", "output_dir", "seed"):
        if ctx.get_parameter_source(name) == click.core.ParameterSource.COMMANDLINE:
            raise click.UsageError(f"--verify-parts reads the part stamps in DIR and cannot be combined with --{name}.")
    if datagen_part is not None:
        raise click.UsageError("--verify-parts cannot be combined with --datagen-part.")
    try:
        manifest = verify_part_set(directory)
    except (DatagenBackendError, OSError, RuntimeError) as exc:
        console.print(f"[red]❌ {escape(str(exc))}[/red]")
        sys.exit(ExitCode.ERROR)
    console.print(f"Part set verified; wrote {manifest}")


def _verify_digests(ctx: click.Context, directory: Path) -> None:
    for param in ctx.command.params:
        if param.name in ("verify_digests", "verbose"):
            continue
        if ctx.get_parameter_source(param.name) == click.core.ParameterSource.COMMANDLINE:
            raise click.UsageError(f"--verify-digests cannot be combined with {param.opts[0]}.")
    try:
        manifest = load_manifest(directory / MANIFEST_FILENAME)
        if not isinstance(manifest, dict) or not isinstance(manifest.get("tables"), dict):
            raise ValueError(f"{directory / MANIFEST_FILENAME} is not a datagen manifest")
        if manifest.get("benchmark") == "tpcdi":
            from benchbox.core.tpcdi.phases import check_staging

            check_staging(directory, scale_factor=manifest["scale_factor"])
        elif not require_verified_part_set(directory, manifest=manifest, verify_digests=True):
            verify_dataset_digests(manifest, directory)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
        console.print(f"[red]❌ {escape(str(exc))}[/red]")
        sys.exit(ExitCode.ERROR)
    console.print("Digests verified")


def _parse_run_args(args: list[str]) -> dict:
    parsed: dict[str, object] = {}
    i = 0
    while i < len(args):
        arg = args[i]
        if arg.startswith("--"):
            key = arg[2:].replace("-", "_")
            if i + 1 < len(args) and not args[i + 1].startswith("--"):
                value = args[i + 1]
                i += 2
                if key == "scale":
                    parsed[key] = float(value)
                elif key == "seed":
                    parsed[key] = int(value)
                else:
                    parsed[key] = value
            else:
                parsed[key] = True
                i += 1
        else:
            i += 1
    return parsed


__all__ = ["datagen"]
