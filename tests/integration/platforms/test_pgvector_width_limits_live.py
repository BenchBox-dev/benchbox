from __future__ import annotations

from unittest.mock import patch

import pytest

from benchbox.core.tuning.interface import PlatformOptimizationConfiguration, UnifiedTuningConfiguration
from benchbox.core.vector_search import VectorSearchBenchmark, pgvector
from benchbox.core.vector_search.ann import HnswTuning
from benchbox.platforms.postgresql import PostgreSQLAdapter
from tests.integration.test_hnsw_settings_database_reuse import _run, _tuning_file

from .conftest import skip_unless_docker_service

pytestmark = [
    pytest.mark.integration,
    pytest.mark.docker_integration,
    pytest.mark.live_integration,
    pytest.mark.live_postgresql,
]


def _adapter(database, **config):
    skip_unless_docker_service("localhost", 5432, platform="PostgreSQL")
    return PostgreSQLAdapter(
        host="localhost", port=5432, username="benchbox", password="benchbox", database=database, **config
    )


@pytest.mark.parametrize(("dimensions", "q5_status"), [(2_000, "SUCCESS"), (2_001, "SKIPPED")])
def test_q5_runs_up_to_the_index_limit_and_is_skipped_above_it(tmp_path, dimensions, q5_status):
    adapter = _adapter(f"benchbox_vector_{dimensions}")
    benchmark = VectorSearchBenchmark(0.1, output_dir=tmp_path, dimensions=dimensions, quiet=True)
    benchmark.generate_data()

    result = adapter.run_benchmark(benchmark)

    rows = {row["query_id"]: row for row in result.query_results}
    assert rows["Q5"]["status"] == q5_status, rows["Q5"]
    assert {row["status"] for query_id, row in rows.items() if query_id != "Q5"} == {"SUCCESS"}
    if q5_status == "SKIPPED":
        assert "at most 2,000 dimensions; the vectors have 2,001" in str(rows["Q5"])


def test_failed_index_setup_recovers_before_the_next_query(tmp_path):
    adapter = _adapter("benchbox_vector_setup_error")
    benchmark = VectorSearchBenchmark(0.01, output_dir=tmp_path, quiet=True)
    benchmark.generate_data()

    def fail(connection, _tuning):
        connection.execute("SELECT 1 / 0")

    with patch.object(pgvector, "verify_pgvector_settings", side_effect=fail) as check:
        result = adapter.run_benchmark(benchmark)
    assert check.call_count == 1
    rows = {row["query_id"]: row for row in result.query_results}
    assert rows["Q5"]["status"] == "FAILED"
    assert "division by zero" in rows["Q5"]["error_message"]
    assert all(rows[q]["status"] == "SUCCESS" for q in ("Q1", "Q2", "Q3", "Q4", "Q6"))


def test_changing_only_ef_search_keeps_the_loaded_database(tmp_path):
    import psycopg

    skip_unless_docker_service("localhost", 5432, platform="PostgreSQL")
    database = "benchbox_vector_reuse"
    server = {"host": "localhost", "port": 5432, "user": "benchbox", "password": "benchbox", "dbname": "postgres"}
    benchmark = VectorSearchBenchmark(0.01, output_dir=tmp_path, quiet=True)
    benchmark.generate_data()
    with psycopg.connect(**server, autocommit=True) as connection:
        connection.execute(f"DROP DATABASE IF EXISTS {database} WITH (FORCE)")
    runs = []
    for ef_search in (128, 512):
        tuning = UnifiedTuningConfiguration(
            platform_optimizations=PlatformOptimizationConfiguration(hnsw_settings={"ef_search": ef_search})
        )
        tuning.disable_all_constraints()
        adapter = _adapter(database, tuning_enabled=True, tuning_config=tuning)
        result = adapter.run_benchmark(benchmark)
        [q5] = {row["status"] for row in result.query_results if row["query_id"] == "Q5"}
        assert result.tuning_validation_status == ("applied_unverified" if runs else "applied_verified")
        receipt = result.applied_tuning_ledger["receipt"]
        assert receipt["corroborated"] is (not runs)
        [entry] = [row for row in receipt["entries"] if row["verdict"] == "corroborated"]
        assert entry["evidence"] == {"ef_search": ef_search}
        statements = [entry.statement for entry in adapter._applied_tuning_ledger.tuning_statements]
        with psycopg.connect(**server) as connection:
            [(oid,)] = connection.execute("SELECT oid FROM pg_database WHERE datname = %s", (database,)).fetchall()
        runs.append((q5, f"SET hnsw.ef_search = {ef_search}" in statements, adapter.database_was_reused, oid))

    first, second = runs
    assert first[:3] == ("SUCCESS", True, False)
    assert second == ("SUCCESS", True, True, first[3])
