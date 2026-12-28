from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from benchbox.core.equivalence.builders.base import CrossSurfaceData, _assemble_simple_duckdb_cell


def build_vector_search_duckdb(scale_factor: float, output_dir: Path) -> CrossSurfaceData:
    from benchbox.core.dataframe.query_resolution import registry_dataframe_queries
    from benchbox.core.vector_search.benchmark import VectorSearchBenchmark
    from benchbox.core.vector_search.oracle import exact_neighbors
    from benchbox.core.vector_search.workload import QUERIES

    benchmark = VectorSearchBenchmark(scale_factor=scale_factor, dimensions=64, output_dir=output_dir)
    queries = {q.query_id: q for q in registry_dataframe_queries("vector_search")}
    data = _assemble_simple_duckdb_cell(
        benchmark, output_dir, ["vectors", "vector_queries"], label="Vector Search", dataframe_query=queries.__getitem__
    )
    try:
        vectors = data.connection.execute("SELECT id, embedding, category FROM vectors").fetchall()
        probes = dict(data.connection.execute("SELECT query_id, query_vector FROM vector_queries").fetchall())
        exact = [key for key, query in QUERIES.items() if not query.indexed]
        for key in exact:
            query = QUERIES[key]
            reference = exact_neighbors(query, vectors, probes[query.probe_id])
            reference.verify(data.connection.execute(data.reference_sql(key)).fetchall())
        return replace(data, query_ids=exact)
    except Exception:
        data.connection.close()
        raise
