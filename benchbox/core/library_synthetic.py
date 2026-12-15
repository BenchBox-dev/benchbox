from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
from pathlib import Path
from typing import Any

from benchbox.core.native_organization import NativeOrganizationMixin
from benchbox.utils.compression_mixin import CompressionMixin
from benchbox.utils.datagen_backend import (
    NATIVE_BACKEND_NAME,
    BoundDatagenBackend,
    resolve_installed_package_version,
)
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME, load_manifest
from benchbox.utils.datagen_version import manifest_datagen_is_current
from benchbox.utils.generation_marker import generation_in_progress
from benchbox.utils.native_datagen import (
    NativeDatagenMixin,
    generate_native_benchmark_tables,
    load_benchbox_datagen,
)

SYNTHETIC_ENTRY_METADATA: Mapping[str, Any] = {
    "csv_delimiter": ",",
    "csv_has_header": True,
    "csv_null_marker": "",
    "csv_normalize_booleans": False,
}


def library_synthetic_provenance() -> dict[str, Any]:
    return {
        "source": "synthetic",
        "generator": NATIVE_BACKEND_NAME,
        "generator_version": str(load_benchbox_datagen().__version__),
        "expected_sha256": {},
        "observed_sha256": {},
        "promotion_eligible": False,
    }


def settle_source_binding(benchmark: Any, *, synthetic: bool) -> None:
    benchmark.datagen_binding = (
        BoundDatagenBackend(NATIVE_BACKEND_NAME, resolve_installed_package_version(NATIVE_BACKEND_NAME))
        if synthetic
        else BoundDatagenBackend("legacy")
    )


class LibrarySyntheticSource(NativeOrganizationMixin, NativeDatagenMixin, CompressionMixin):
    native_options_in_identity = True
    uses_native_datagen = True

    def __init__(
        self,
        benchmark: str,
        label: str,
        scale_factor: float,
        schemas: Mapping[str, Mapping[str, Any]],
        *,
        seed: int | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.benchmark = benchmark
        self.label = label
        self.scale_factor = scale_factor
        self.schemas = schemas
        self.seed = seed

    def generate(
        self,
        output_dir: Path,
        tables: Collection[str],
        *,
        extra_metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Path]:
        output_dir.mkdir(parents=True, exist_ok=True)
        self.extra_manifest_metadata = dict(extra_metadata or {})
        expected_rows = load_benchbox_datagen().row_counts(self.benchmark, float(self.scale_factor))
        paths = generate_native_benchmark_tables(
            self,
            self.benchmark,
            output_dir,
            label=self.label,
            expected_rows=expected_rows,
            schemas=self.schemas,
            tables=tables,
            seed=self.seed,
            entry_metadata=SYNTHETIC_ENTRY_METADATA,
        )
        return {table: paths[table] for table in self.schemas if table in paths}

    def reusable_tables(
        self,
        output_dir: Path,
        tables: Collection[str],
        manifest_matches: Callable[[dict[str, Any]], bool],
    ) -> dict[str, Path] | None:
        if generation_in_progress(output_dir):
            return None
        try:
            manifest = load_manifest(output_dir / MANIFEST_FILENAME)
            scale_factor = float(manifest.get("scale_factor", -1))
        except (OSError, ValueError, TypeError):
            return None
        if (
            str(manifest.get("benchmark", "")).lower() != self.benchmark
            or scale_factor != float(self.scale_factor)
            or manifest.get("native_seed") != self.seed
            or not manifest_matches(manifest)
            or not self.manifest_matches_datagen_identity(manifest)
            or not manifest_datagen_is_current(
                manifest,
                benchmark=self.benchmark,
                expected_backend=NATIVE_BACKEND_NAME,
                expected_backend_version=resolve_installed_package_version(NATIVE_BACKEND_NAME),
            )
        ):
            return None
        paths = self._native_table_paths_from_manifest(output_dir) or {
            table: output_dir / self.get_compressed_filename(f"{table}.csv")
            for table in self.schemas
            if table in tables
        }
        return paths if set(paths) == set(tables) and all(path.exists() for path in paths.values()) else None
