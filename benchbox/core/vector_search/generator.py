# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

import csv
from pathlib import Path
from typing import Union

import numpy as np

from benchbox.core.manifest_utils import write_delimited_manifest
from benchbox.utils.cloud_storage import CloudStorageGeneratorMixin, create_path_handler
from benchbox.utils.compression_mixin import CompressionMixin
from benchbox.utils.datagen_backend import (
    NATIVE_BACKEND_NAME,
    NATIVE_MAX_VECTOR_DIMENSIONS,
    DatagenBackendError,
    resolve_bound_backend,
)
from benchbox.utils.datagen_manifest import DataGenerationManifest, require_manifest_files, resolve_compression_metadata
from benchbox.utils.native_datagen import NativeDatagenMixin, write_native_tables

try:
    from cloudpathlib import CloudPath

    PathLike = Union[Path, CloudPath]
except ImportError:
    PathLike = Path

NUM_QUERY_VECTORS = 100

BASE_VECTORS = 1_000_000

NUM_CATEGORIES = 10

_SEED = 42

VECTOR_SEARCH_TABLES = ("vectors", "vector_queries")


def _generate_unit_vectors(n: int, dim: int, rng: np.random.Generator) -> np.ndarray:
    vecs = rng.standard_normal((n, dim)).astype(np.float32)
    norms = np.linalg.norm(vecs, axis=1, keepdims=True)
    norms = np.where(norms == 0, 1.0, norms)
    return vecs / norms


def _array_to_csv(arr: np.ndarray) -> str:
    vals = ",".join(f"{v:.6g}" for v in arr)
    return f"[{vals}]"


class VectorSearchDataGenerator(NativeDatagenMixin, CompressionMixin, CloudStorageGeneratorMixin):
    def __init__(
        self,
        scale_factor: float = 1.0,
        output_dir: Path | None = None,
        *,
        dimensions: int = 128,
        verbose: int | bool = 0,
        quiet: bool = False,
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)

        if scale_factor <= 0:
            raise ValueError(f"scale_factor must be positive, got {scale_factor}")
        if dimensions < 1:
            raise ValueError(f"dimensions must be >= 1, got {dimensions}")

        self.scale_factor = scale_factor
        self.output_dir = create_path_handler(output_dir) if output_dir else Path.cwd()
        self.dimensions = dimensions

        if isinstance(verbose, bool):
            self.verbose_level = 1 if verbose else 0
        else:
            self.verbose_level = int(verbose or 0)
        self.verbose_enabled = self.verbose_level >= 1 and not quiet
        self.quiet = bool(quiet)

        self._manifest_row_counts: dict[str, int] = {}

    def generate_data(self, tables: list[str] | None = None) -> dict[str, str]:
        table_paths = self._handle_cloud_or_local_generation(
            self.output_dir,
            lambda output_dir: self._generate_local(output_dir, tables),
            False,
        )
        if not self._native_applies(tables):
            self._write_manifest(table_paths)
        return {t: str(p) for t, p in table_paths.items()}

    def _native_applies(self, tables: list[str] | None) -> bool:
        if not self.uses_native_datagen:
            return False
        is_subset = tables is not None and set(tables) != set(VECTOR_SEARCH_TABLES)
        return not (is_subset and resolve_bound_backend(self).is_default)

    def require_native_compatible_options(self) -> None:
        if self.dimensions > NATIVE_MAX_VECTOR_DIMENSIONS:
            raise DatagenBackendError(
                f"--datagen-backend native supports at most {NATIVE_MAX_VECTOR_DIMENSIONS} vector dimensions "
                f"(got {self.dimensions}); use fewer dimensions or pass --datagen-backend legacy."
            )
        super().require_native_compatible_options()

    def _generate_native(self, output_dir: Path, tables: list[str] | None) -> dict[str, Path]:
        self.require_native_compatible_options()
        if tables is not None and set(tables) != set(VECTOR_SEARCH_TABLES):
            raise DatagenBackendError(
                "--datagen-backend native generates all Vector Search tables together; "
                "remove the table selection or pass --datagen-backend legacy."
            )
        options = {"dimensions": self.dimensions}
        generation = write_native_tables("vector_search", self.scale_factor, output_dir, options=options)
        manifest = DataGenerationManifest(
            output_dir=output_dir,
            benchmark="vector_search",
            scale_factor=self.scale_factor,
            compression=resolve_compression_metadata(self),
            extra_metadata={"row_counts_source": "measured", "native_options": options},
            generator_backend=NATIVE_BACKEND_NAME,
            generator_backend_version=generation.version,
        )
        entry_metadata = {
            "csv_delimiter": "|",
            "csv_has_header": True,
            "csv_null_marker": None,
            "csv_normalize_booleans": False,
            "csv_quote": None,
        }
        for table, table_file in generation.files.items():
            manifest.add_entry(
                table,
                table_file.path,
                row_count=table_file.rows,
                size_bytes=table_file.size_bytes,
                metadata=entry_metadata,
            )
        require_manifest_files(manifest.file_counts()[1], label="Vector Search", output_dir=output_dir)
        expected = {
            "vectors": max(1, int(BASE_VECTORS * self.scale_factor)),
            "vector_queries": NUM_QUERY_VECTORS,
        }
        generated = {table: table_file.rows for table, table_file in generation.files.items()}
        if generated != expected:
            raise DatagenBackendError(
                f"benchbox-datagen produced Vector Search row counts {generated} but the benchmark requires "
                f"{expected} at scale factor {self.scale_factor:g}"
            )
        manifest.write()
        return {table: table_file.path for table, table_file in generation.files.items()}

    def _generate_local(
        self,
        output_dir: Path,
        tables: list[str] | None = None,
    ) -> dict[str, str]:
        if self._native_applies(tables):
            output_dir.mkdir(parents=True, exist_ok=True)
            return {table: str(path) for table, path in self._generate_native(output_dir, tables).items()}

        if tables is None:
            tables = list(VECTOR_SEARCH_TABLES)

        original_dir = self.output_dir
        self.output_dir = output_dir
        try:
            output_dir.mkdir(parents=True, exist_ok=True)
            rng = np.random.default_rng(_SEED)
            file_paths: dict[str, Path] = {}
            self._manifest_row_counts = {}

            if "vectors" in tables:
                file_paths["vectors"] = self._generate_vectors(output_dir, rng)
            if "vector_queries" in tables:
                query_rng = np.random.default_rng(_SEED + 1)
                file_paths["vector_queries"] = self._generate_query_vectors(output_dir, query_rng)

            return {t: str(p) for t, p in file_paths.items()}
        finally:
            self.output_dir = original_dir

    def _generate_vectors(self, output_dir: Path, rng: np.random.Generator) -> Path:
        num_vectors = max(1, int(BASE_VECTORS * self.scale_factor))
        filename = self.get_compressed_filename("vectors.csv")
        file_path = output_dir / filename

        categories = [f"category_{i:02d}" for i in range(1, NUM_CATEGORIES + 1)]

        with self.open_output_file(file_path, "wt") as f:
            writer = csv.writer(f, delimiter="|")
            writer.writerow(["id", "embedding", "category", "doc_id"])

            batch = 10_000
            written = 0
            for batch_start in range(0, num_vectors, batch):
                batch_size = min(batch, num_vectors - batch_start)
                vecs = _generate_unit_vectors(batch_size, self.dimensions, rng)
                for i in range(batch_size):
                    row_id = batch_start + i + 1
                    cat = categories[row_id % NUM_CATEGORIES]
                    doc_id = f"doc_{row_id}"
                    writer.writerow([row_id, _array_to_csv(vecs[i]), cat, doc_id])
                    written += 1

        self._manifest_row_counts["vectors"] = written
        return file_path

    def _generate_query_vectors(self, output_dir: Path, rng: np.random.Generator) -> Path:
        filename = self.get_compressed_filename("vector_queries.csv")
        file_path = output_dir / filename

        vecs = _generate_unit_vectors(NUM_QUERY_VECTORS, self.dimensions, rng)

        with self.open_output_file(file_path, "wt") as f:
            writer = csv.writer(f, delimiter="|")
            writer.writerow(["query_id", "query_vector"])
            for i in range(NUM_QUERY_VECTORS):
                writer.writerow([i + 1, _array_to_csv(vecs[i])])

        self._manifest_row_counts["vector_queries"] = NUM_QUERY_VECTORS
        return file_path

    def _write_manifest(self, table_paths: dict[str, Path]) -> None:
        write_delimited_manifest(self, "vector_search", table_paths, self._manifest_row_counts, has_header=True)
