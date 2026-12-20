from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb

from benchbox.core.vector_search.benchmark import VectorSearchBenchmark
from benchbox.core.vector_search.generator import NUM_QUERY_VECTORS, vector_count
from benchbox.platforms.duckdb import DuckDBAdapter
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME, load_manifest


def synthetic(connection: duckdb.DuckDBPyConnection) -> str:
    with TemporaryDirectory() as directory:
        root = Path(directory)
        benchmark = VectorSearchBenchmark(scale_factor=0.001, dimensions=64, output_dir=root, compression_enabled=False)
        benchmark.generate_data()
        adapter = DuckDBAdapter()
        adapter.create_schema(benchmark, connection)
        counts, _, _ = adapter.load_data(benchmark, connection, root)
        if counts != {
            "vectors": vector_count(benchmark.scale_factor, benchmark.dimensions),
            "vector_queries": NUM_QUERY_VECTORS,
        }:
            raise ValueError("Incomplete vector study input")
        return load_manifest(root / MANIFEST_FILENAME)["data_generation_identity_hash"]
