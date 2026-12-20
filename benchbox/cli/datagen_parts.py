from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from benchbox.cli.shared import console
from benchbox.utils.native_parts import PartSetError, generate_part_slice, parse_part_spec
from benchbox.utils.output_path import normalize_output_root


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
