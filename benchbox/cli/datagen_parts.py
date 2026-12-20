from __future__ import annotations

import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from rich.markup import escape

from benchbox.cli.exit_codes import ExitCode
from benchbox.cli.shared import console
from benchbox.core.native_parts import PartSetError, generate_part_slice, parse_part_spec
from benchbox.utils.datagen_backend import DatagenBackendError
from benchbox.utils.output_path import normalize_output_root


def run_requested_part(params: Mapping[str, Any]) -> None:
    try:
        generate_requested_part(
            params["datagen_part"],
            benchmark=params.get("benchmark"),
            scale=params["scale"],
            output=params.get("output"),
            phases=params["phases"],
            seed=params.get("seed"),
            datagen_backend=params.get("datagen_backend"),
            dry_run=params.get("dry_run"),
            compression=params.get("compression"),
            benchmark_options=params.get("benchmark_option_pairs") or (),
        )
    except DatagenBackendError as exc:
        console.print(f"[red]❌ {escape(str(exc))}[/red]")
        sys.exit(ExitCode.USAGE)


def generate_requested_part(
    spec: str,
    *,
    benchmark: str | None,
    scale: float,
    output: str | None,
    phases: str,
    seed: int | None,
    datagen_backend: str | None,
    dry_run: str | None,
    compression: Any = None,
    benchmark_options: Sequence[tuple[str, str]] = (),
) -> Path:
    selection = parse_part_spec(spec)
    requested = {phase.strip() for phase in phases.split(",") if phase.strip()}
    if requested != {"generate"}:
        raise PartSetError(
            f"--datagen-part only generates data; got --phases {phases}. "
            "Generate every part first, run `benchbox datagen --verify-parts DIR`, then load the directory."
        )
    if dry_run:
        raise PartSetError("--datagen-part cannot be combined with --dry-run")
    if compression is not None and getattr(compression, "enabled", True):
        raise PartSetError("--compression is not supported with --datagen-part: part mode does not support it yet")
    if benchmark_options:
        names = ", ".join(sorted(name for name, _ in benchmark_options))
        raise PartSetError(
            f"--benchmark-option {names} is not supported with --datagen-part: part mode does not support it yet"
        )
    if not benchmark:
        raise PartSetError("--datagen-part requires --benchmark")
    if not output:
        raise PartSetError("--datagen-part requires --output: every node writes into the same part-set directory")
    stamp = generate_part_slice(
        benchmark,
        scale,
        Path(str(normalize_output_root(output, benchmark, scale))),
        selection,
        seed=seed,
        requested_backend=datagen_backend,
    )
    console.print(f"Wrote part {selection.label} of {selection.parts} into {stamp.parent}")
    return stamp
