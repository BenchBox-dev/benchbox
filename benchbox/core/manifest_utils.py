from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from benchbox.utils.datagen_manifest import DataGenerationManifest, resolve_compression_metadata


def write_generator_manifest(
    generator: Any,
    benchmark_name: str,
    table_paths: dict[str, Path | Sequence[Path]],
    row_counts: dict[str, int | Sequence[int]],
    metadata: dict[str, Any] | None = None,
    *,
    extra_metadata: dict[str, Any] | None = None,
    header_on_first_part_only: bool = False,
) -> None:
    if not table_paths:
        return

    manifest = DataGenerationManifest(
        output_dir=generator.output_dir,
        benchmark=benchmark_name,
        scale_factor=generator.scale_factor,
        compression=resolve_compression_metadata(generator),
        parallel=1,
        seed=None,
        extra_metadata=extra_metadata,
    )

    for table, path in table_paths.items():
        row_count = row_counts.get(table, 0)
        if not isinstance(path, (list, tuple)):
            manifest.add_entry(table, path, row_count=int(row_count), metadata=metadata)
            continue
        parts = list(path)
        part_rows = [row_count] * len(parts) if isinstance(row_count, int) and len(parts) == 1 else row_count
        if isinstance(part_rows, int) or len(part_rows) != len(parts):
            raise ValueError(f"{table}: row_counts must list one count per part file")
        for index, (part, rows) in enumerate(zip(parts, part_rows, strict=True)):
            part_metadata = metadata
            if header_on_first_part_only and metadata is not None and "csv_has_header" in metadata:
                part_metadata = {**metadata, "csv_has_header": bool(metadata["csv_has_header"]) and index == 0}
            manifest.add_entry(table, part, row_count=int(rows), metadata=part_metadata)

    manifest.write()


def write_delimited_manifest(
    generator: Any,
    benchmark_name: str,
    table_paths: dict[str, Path | Sequence[Path]],
    row_counts: dict[str, int | Sequence[int]],
    *,
    header_on_first_part_only: bool = False,
    delimiter: str = "|",
    has_header: bool = False,
    null_marker: str | None = None,
    normalize_booleans: bool = False,
    quote: str | None = None,
    extra_metadata: dict[str, Any] | None = None,
) -> None:
    write_generator_manifest(
        generator,
        benchmark_name,
        table_paths,
        row_counts,
        metadata={
            "csv_delimiter": delimiter,
            "csv_has_header": has_header,
            "csv_null_marker": null_marker,
            "csv_normalize_booleans": normalize_booleans,
            "csv_quote": quote,
        },
        header_on_first_part_only=header_on_first_part_only,
        extra_metadata=extra_metadata,
    )
