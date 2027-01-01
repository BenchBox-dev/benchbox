from __future__ import annotations

import logging
from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

from benchbox.core.native_dialects import native_entry_metadata
from benchbox.core.native_organization import NativeOrganizationMixin
from benchbox.utils.compression_mixin import CompressionMixin
from benchbox.utils.datagen_backend import (
    NATIVE_BACKEND_NAME,
    BoundDatagenBackend,
    resolve_bound_backend,
    resolve_installed_package_version,
)
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME, load_manifest, read_source_manifest
from benchbox.utils.datagen_version import manifest_datagen_is_current
from benchbox.utils.generation_marker import generation_in_progress
from benchbox.utils.native_datagen import (
    NativeDatagenMixin,
    data_organization_in_effect,
    generate_native_benchmark_tables,
    load_benchbox_datagen,
    paths_exist,
)
from benchbox.utils.organized_publication import owned_table_paths, record_replaceable_files


def library_synthetic_provenance() -> dict[str, Any]:
    return {
        "source": "synthetic",
        "generator": NATIVE_BACKEND_NAME,
        "generator_version": str(load_benchbox_datagen().__version__),
        "expected_sha256": {},
        "observed_sha256": {},
        "promotion_eligible": False,
    }


logger = logging.getLogger(__name__)


@contextmanager
def owning_a_failed_download(downloader: CompressionMixin, directory: Path, tables: Collection[str]) -> Iterator[None]:
    files = {table: directory / downloader.get_compressed_filename(f"{table}.csv") for table in tables}
    earlier = {path for path in files.values() if path.exists()}
    try:
        yield
    except BaseException:
        owned = owned_table_paths(directory, read_source_manifest(directory))
        for table, path in files.items():
            if path.exists() and path not in earlier:
                owned.setdefault(table, set()).add(path.name)
        if owned:
            record_replaceable_files(directory, owned)
        raise


def flatten_table_paths(tables: Mapping[str, Path | list[Path]]) -> list[str | Path]:
    return [path for entry in tables.values() for path in (entry if isinstance(entry, list) else (entry,))]


def holds_synthetic_fallback(manifest: Mapping[str, Any]) -> bool:
    provenance = manifest.get("source_provenance") or {}
    records = [provenance] if "source" in provenance else list(provenance.values())
    return bool(records) and all(
        isinstance(record, Mapping) and record.get("source") == "synthetic" for record in records
    )


def synthetic_binding(benchmark: Any) -> BoundDatagenBackend:
    return replace(
        resolve_bound_backend(benchmark),
        name=NATIVE_BACKEND_NAME,
        version=resolve_installed_package_version(NATIVE_BACKEND_NAME),
    )


def settle_source_binding(benchmark: Any, *, synthetic: bool) -> None:
    if not synthetic and (benchmark._data_organization is not None or data_organization_in_effect(benchmark)):
        logger.warning(
            "Downloaded source data is not sorted, clustered or partitioned; the requested file layout applies only "
            "to synthetic data"
        )
    if synthetic:
        benchmark.datagen_binding = synthetic_binding(benchmark)
        return
    bound = resolve_bound_backend(benchmark)
    benchmark.datagen_binding = BoundDatagenBackend(
        "legacy", table_format=bound.table_format, parquet_codec=bound.parquet_codec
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
        binding: BoundDatagenBackend | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.datagen_binding = binding
        self.benchmark = benchmark
        self.label = label
        self.scale_factor = scale_factor
        self.schemas = schemas
        self.seed = seed

    @classmethod
    def for_benchmark(
        cls, benchmark: Any, name: str, label: str, schemas: Mapping[str, Mapping[str, Any]]
    ) -> LibrarySyntheticSource:
        return cls(
            name,
            label,
            benchmark.scale_factor,
            schemas,
            seed=benchmark.seed,
            binding=synthetic_binding(benchmark),
            data_organization=benchmark._data_organization,
            **benchmark._compression_kwargs,
        )

    def generate(
        self,
        output_dir: Path,
        tables: Collection[str],
        *,
        extra_metadata: Mapping[str, Any] | None = None,
        before_publish: Callable[[Mapping[str, Path]], None] | None = None,
        before_unlink: Callable[[Path], None] | None = None,
    ) -> dict[str, Path | list[Path]]:
        output_dir.mkdir(parents=True, exist_ok=True)
        self.extra_manifest_metadata = dict(extra_metadata or {})
        self.native_before_publish = before_publish
        self.native_before_unlink = before_unlink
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
            entry_metadata=native_entry_metadata(self.benchmark, 1),
        )
        return {table: paths[table] for table in self.schemas if table in paths}

    def reusable_tables(
        self,
        output_dir: Path,
        tables: Collection[str],
        manifest_matches: Callable[[dict[str, Any]], bool],
    ) -> dict[str, Path | list[Path]] | None:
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
            )
        ):
            return None
        paths: dict[str, Path | list[Path]] = self._native_table_paths_from_manifest(output_dir, manifest) or {
            table: output_dir / self.get_compressed_filename(f"{table}.csv")
            for table in self.schemas
            if table in tables
        }
        return paths if set(paths) == set(tables) and all(paths_exist(path) for path in paths.values()) else None
