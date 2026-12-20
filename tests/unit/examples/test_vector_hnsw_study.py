from __future__ import annotations

import os

import duckdb
import pytest

from benchbox.core.query_catalog_base import QuerySkippedError
from benchbox.core.vector_search.ann import load_vss
from examples.use_cases.vector_hnsw_study import GRAPHS, PLAN, Build, Graph, Search, Sweep, _effort
from examples.use_cases.vector_probe_study import Attempt, Measurement, measure

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _sweep():
    attempts = [
        Attempt(
            probe=probe,
            status="success",
            measurement=Measurement(operator="HNSW_INDEX_SCAN", exact_ms=10.0, indexed_ms=float(i), recall_at_10=0.8),
        )
        for i, probe in enumerate(PLAN.orders()[0], 1)
    ]
    builds = [
        Build(
            graph=g,
            data_identity="same",
            engine="2.0.1",
            extension="local",
            rows=1986,
            copy_ms=20.0,
            build_ms=800.0,
            index_estimate_bytes=None,
            rss_before_bytes=1000,
            rss_after_bytes=1200,
            process_peak_bytes=2400,
            searches=[Search(effort=e, attempts=attempts) for e in g.efforts()],
        )
        for g in GRAPHS
    ]
    return Sweep(plan=PLAN, builds=builds, generator_version="0.4.5")


def test_lookup_summary_excludes_build_copy_and_truth():
    rows = Sweep.model_validate_json(_sweep().model_dump_json()).table()
    assert len(rows) == 7
    for result in rows:
        assert result["index_estimate_bytes"] is None
        assert result["serial_qps"] == pytest.approx(20000 / 210)
        assert result["p95_ms"] == 19
        assert result["p99_ms"] is None
        assert result["recall_at_10"] == pytest.approx(0.8)


def test_reject_changed_data_or_repeated_probe_in_export():
    sweep = _sweep()
    sweep.builds[0].data_identity = "different"
    with pytest.raises(ValueError, match="Inputs"):
        Sweep.model_validate_json(sweep.model_dump_json())
    attempts = sweep.builds[0].searches[0].attempts
    attempts[1] = attempts[0]
    with pytest.raises(ValueError, match="cohort"):
        Sweep.model_validate_json(sweep.model_dump_json())


@pytest.mark.parametrize("values", [{"m": 0}, {"construction": -1}, {"m": 8, "construction": 256}])
def test_reject_invalid_graph_combinations(values):
    with pytest.raises(ValueError):
        Graph(**values)


def test_override_restored_on_failed_query_and_unindexed_scan_refused():
    directory = os.environ.get("DUCKDB_EXTENSION_DIRECTORY")
    with duckdb.connect(config={"extension_directory": directory} if directory else {}) as conn:
        try:
            load_vss(conn)
        except QuerySkippedError as exc:
            pytest.skip(str(exc))
        with _effort(conn, 64):
            assert conn.execute("SELECT current_setting('hnsw_ef_search')").fetchone()[0] == 64
        assert conn.execute("SELECT value FROM duckdb_settings() WHERE name='hnsw_ef_search'").fetchone() == (None,)
        conn.execute("SET hnsw_ef_search = 47")
        with pytest.raises(duckdb.Error):
            with _effort(conn, 32):
                assert conn.execute("SELECT current_setting('hnsw_ef_search')").fetchone()[0] == 32
                conn.execute("SELECT * FROM missing_vectors")
        with pytest.raises(ValueError, match="Unsupported"):
            with _effort(conn, 0):
                pytest.fail("An ignored override would mislabel the search")
        assert conn.execute("SELECT current_setting('hnsw_ef_search')").fetchone()[0] == 47
        conn.execute("CREATE TABLE vectors AS SELECT 1 AS id, [1,0]::FLOAT[2] AS embedding")
        conn.execute("CREATE TABLE vector_queries AS SELECT 1 AS query_id, [1,0]::FLOAT[2] AS query_vector")
        attempt = measure(conn, "SELECT id, 1.0 FROM vectors", 1)
        assert attempt.status == "skipped" and attempt.measurement is None
