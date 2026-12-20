from __future__ import annotations

import pytest

from benchbox.core.equivalence.builders.vector_search import build_vector_search_duckdb
from benchbox.core.vector_search.oracle import exact_neighbors
from benchbox.core.vector_search.workload import QUERIES
from benchbox.platforms.dataframe.pyspark_df import PySparkDataFrameAdapter
from tests.unit.platforms.pyspark.conftest import PYSPARK_SQL_SKIP_REASON, PYSPARK_SQL_TESTS_SKIPPED

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
    pytest.mark.usefixtures("spark_runtime_environment"),
    pytest.mark.xdist_group("pyspark"),
    pytest.mark.skipif(PYSPARK_SQL_TESTS_SKIPPED, reason=PYSPARK_SQL_SKIP_REASON),
]


def test_native_spark_neighbors_match_source_vectors(tmp_path, pyspark_test_environment):
    data = build_vector_search_duckdb(0.001, tmp_path)
    try:
        vectors = data.connection.execute("SELECT id, embedding, category FROM vectors").fetchall()
        probes = dict(data.connection.execute("SELECT query_id, query_vector FROM vector_queries").fetchall())
    finally:
        data.connection.close()
    with PySparkDataFrameAdapter(master="local[1]", driver_memory="1g", working_dir=tmp_path) as adapter:
        ctx = adapter.load_benchmark_into_context(data.benchmark, data.data_dir, scale_factor=0.001)
        for key in ("Q1", "Q2", "Q3", "Q4", "Q6"):
            query = QUERIES[key]
            rows = data.dataframe_query(key).execute(ctx, "expression").collect()
            exact_neighbors(query, vectors, probes[query.probe_id]).verify(rows)
