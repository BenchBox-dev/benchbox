from __future__ import annotations

import pytest

from benchbox.core.vector_search import VectorSearchBenchmark
from benchbox.platforms.postgresql import PostgreSQLAdapter

from .conftest import skip_unless_docker_service

pytestmark = [
    pytest.mark.integration,
    pytest.mark.docker_integration,
    pytest.mark.live_integration,
    pytest.mark.live_postgresql,
]


@pytest.mark.parametrize(("dimensions", "q5_status"), [(2_000, "SUCCESS"), (2_001, "SKIPPED")])
def test_q5_runs_up_to_the_index_limit_and_is_skipped_above_it(tmp_path, dimensions, q5_status):
    skip_unless_docker_service("localhost", 5432, platform="PostgreSQL")
    adapter = PostgreSQLAdapter(
        host="localhost",
        port=5432,
        username="benchbox",
        password="benchbox",
        database=f"benchbox_vector_{dimensions}",
    )
    benchmark = VectorSearchBenchmark(0.01, output_dir=tmp_path, dimensions=dimensions, quiet=True)
    benchmark.generate_data()

    result = adapter.run_benchmark(benchmark)

    rows = {row["query_id"]: row for row in result.query_results}
    assert rows["Q5"]["status"] == q5_status, rows["Q5"]
    assert {row["status"] for query_id, row in rows.items() if query_id != "Q5"} == {"SUCCESS"}
    if q5_status == "SKIPPED":
        assert "at most 2,000 dimensions; the vectors have 2,001" in rows["Q5"]["error"]
