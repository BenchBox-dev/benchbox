# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

import csv
import tempfile
from pathlib import Path
from typing import Union

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from benchbox.core.manifest_utils import write_delimited_manifest
from benchbox.core.native_organization import NativeOrganizationMixin
from benchbox.core.vector_search.schema import TABLES as SCHEMA_TABLES
from benchbox.utils.cloud_storage import CloudStorageGeneratorMixin, create_path_handler
from benchbox.utils.compression_mixin import CompressionMixin
from benchbox.utils.datagen_backend import NATIVE_MAX_VECTOR_DIMENSIONS, DatagenBackendError
from benchbox.utils.native_datagen import (
    NativeDatagenMixin,
    generate_native_benchmark_tables,
    native_generation_applies,
    write_native_tables,
)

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


class VectorSearchDataGenerator(
    NativeOrganizationMixin, NativeDatagenMixin, CompressionMixin, CloudStorageGeneratorMixin
):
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
        return native_generation_applies(self, tables, VECTOR_SEARCH_TABLES)

    def require_native_compatible_options(self) -> None:
        if self.dimensions > NATIVE_MAX_VECTOR_DIMENSIONS:
            raise DatagenBackendError(
                f"--datagen-backend native supports at most {NATIVE_MAX_VECTOR_DIMENSIONS} vector dimensions "
                f"(got {self.dimensions}); use fewer dimensions or pass --datagen-backend legacy."
            )
        super().require_native_compatible_options()

    def _organize_native_tables(self, output_dir, generation, schemas, source_options):
        with tempfile.TemporaryDirectory(prefix="vector_search_parquet_") as library_dir:
            library = write_native_tables(
                "vector_search",
                self.scale_factor,
                Path(library_dir),
                table_format="parquet",
                options={"dimensions": self.dimensions},
            )
            self._library_tables = {table: pq.read_table(file.path) for table, file in library.files.items()}
            try:
                return super()._organize_native_tables(output_dir, generation, schemas, source_options)
            finally:
                self._library_tables = {}

    def _finish_native_table(self, table_name: str, table: pa.Table) -> pa.Table:
        return self._library_tables[table_name]

    def _generate_native(self, output_dir: Path, tables: list[str] | None) -> dict[str, Path]:
        return generate_native_benchmark_tables(
            self,
            "vector_search",
            output_dir,
            label="Vector Search",
            schemas=SCHEMA_TABLES,
            tables=tables,
            expected_rows={
                "vectors": max(1, int(BASE_VECTORS * self.scale_factor)),
                "vector_queries": NUM_QUERY_VECTORS,
            },
            options={"dimensions": self.dimensions},
            entry_metadata={
                "csv_delimiter": "|",
                "csv_has_header": True,
                "csv_null_marker": None,
                "csv_normalize_booleans": False,
                "csv_quote": None,
            },
        )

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
