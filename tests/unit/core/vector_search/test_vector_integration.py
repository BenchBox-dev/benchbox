# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

import os

import pytest

from benchbox.core.query_catalog_base import QuerySkippedError
from benchbox.core.vector_search import VectorSearchBenchmark
from benchbox.core.vector_search.ann import AnnProbe, ann_metrics, prepare_ann

_SMALL_CORPUS = 200
_DIM = 64


pytestmark = [
    pytest.mark.unit,
    pytest.mark.integration,
    pytest.mark.fast,
]


@pytest.fixture(scope="module")
def vector_db(tmp_path_factory):
    import duckdb

    from benchbox.core.vector_search.generator import VectorSearchDataGenerator

    tmp = tmp_path_factory.mktemp("vector_int")

    gen = VectorSearchDataGenerator(
        scale_factor=(_SMALL_CORPUS + 0.5) / 1_000_000,
        output_dir=tmp,
        dimensions=_DIM,
        compression_enabled=False,
    )
    paths = gen.generate_data()

    extension_dir = os.environ.get("DUCKDB_EXTENSION_DIRECTORY")
    config = {"extension_directory": extension_dir} if extension_dir else {}
    conn = duckdb.connect(config=config)
    conn.execute(f"CREATE TABLE vectors (id BIGINT, embedding REAL[{_DIM}], category VARCHAR(50), doc_id VARCHAR(100))")
    conn.execute(f"CREATE TABLE vector_queries (query_id INTEGER, query_vector REAL[{_DIM}])")

    conn.execute(
        f"INSERT INTO vectors "
        f"SELECT id, embedding::REAL[{_DIM}], category, doc_id "
        f"FROM read_csv_auto('{paths['vectors']}', delim='|', header=true, "
        f"columns={{'id':'BIGINT','embedding':'VARCHAR','category':'VARCHAR','doc_id':'VARCHAR'}})"
    )
    conn.execute(
        f"INSERT INTO vector_queries "
        f"SELECT query_id, query_vector::REAL[{_DIM}] "
        f"FROM read_csv_auto('{paths['vector_queries']}', delim='|', header=true, "
        f"columns={{'query_id':'INTEGER','query_vector':'VARCHAR'}})"
    )

    yield {
        "conn": conn,
        "num_vectors": gen._expected_rows()["vectors"],
        "dim": _DIM,
    }

    conn.close()


class TestDuckDBExactSearch:
    def test_data_loads_correct_row_count(self, vector_db):
        conn = vector_db["conn"]
        n = conn.execute("SELECT COUNT(*) FROM vectors").fetchone()[0]
        assert n == vector_db["num_vectors"]

    def test_query_vectors_row_count(self, vector_db):
        from benchbox.core.vector_search.generator import NUM_QUERY_VECTORS

        conn = vector_db["conn"]
        n = conn.execute("SELECT COUNT(*) FROM vector_queries").fetchone()[0]
        assert n == NUM_QUERY_VECTORS

    def test_q1_returns_ten_rows(self, vector_db):
        conn = vector_db["conn"]
        rows = conn.execute(
            "SELECT v.id, array_cosine_similarity(v.embedding, q.query_vector) AS similarity "
            "FROM vectors v "
            "CROSS JOIN (SELECT query_vector FROM vector_queries WHERE query_id = 1) q "
            "ORDER BY similarity DESC LIMIT 10"
        ).fetchall()
        assert len(rows) == 10

    def test_q1_similarities_in_range(self, vector_db):
        conn = vector_db["conn"]
        rows = conn.execute(
            "SELECT array_cosine_similarity(v.embedding, q.query_vector) AS similarity "
            "FROM vectors v "
            "CROSS JOIN (SELECT query_vector FROM vector_queries WHERE query_id = 1) q "
            "ORDER BY similarity DESC LIMIT 10"
        ).fetchall()
        for (sim,) in rows:
            assert -1.01 <= sim <= 1.01, f"Similarity {sim} out of expected range"

    def test_q1_results_are_ordered_descending(self, vector_db):
        conn = vector_db["conn"]
        rows = conn.execute(
            "SELECT array_cosine_similarity(v.embedding, q.query_vector) AS similarity "
            "FROM vectors v "
            "CROSS JOIN (SELECT query_vector FROM vector_queries WHERE query_id = 1) q "
            "ORDER BY similarity DESC LIMIT 10"
        ).fetchall()
        sims = [r[0] for r in rows]
        assert sims == sorted(sims, reverse=True)

    def test_q2_returns_ten_rows(self, vector_db):
        conn = vector_db["conn"]
        rows = conn.execute(
            "SELECT v.id, array_distance(v.embedding, q.query_vector) AS distance "
            "FROM vectors v "
            "CROSS JOIN (SELECT query_vector FROM vector_queries WHERE query_id = 1) q "
            "ORDER BY distance ASC LIMIT 10"
        ).fetchall()
        assert len(rows) == 10

    def test_q2_distances_are_non_negative(self, vector_db):
        conn = vector_db["conn"]
        rows = conn.execute(
            "SELECT array_distance(v.embedding, q.query_vector) AS distance "
            "FROM vectors v "
            "CROSS JOIN (SELECT query_vector FROM vector_queries WHERE query_id = 1) q "
            "ORDER BY distance ASC LIMIT 10"
        ).fetchall()
        for (dist,) in rows:
            assert dist >= 0, f"Negative distance: {dist}"

    def test_q3_filtered_returns_only_target_category(self, vector_db):
        conn = vector_db["conn"]
        rows = conn.execute(
            "SELECT v.id, v.category, array_cosine_similarity(v.embedding, q.query_vector) AS similarity "
            "FROM vectors v "
            "CROSS JOIN (SELECT query_vector FROM vector_queries WHERE query_id = 1) q "
            "WHERE v.category = 'category_01' "
            "ORDER BY similarity DESC LIMIT 10"
        ).fetchall()
        assert len(rows) > 0
        for _, cat, _ in rows:
            assert cat == "category_01"

    def test_q4_returns_hundred_rows(self, vector_db):
        conn = vector_db["conn"]
        rows = conn.execute(
            "SELECT v.id, array_cosine_similarity(v.embedding, q.query_vector) AS similarity "
            "FROM vectors v "
            "CROSS JOIN (SELECT query_vector FROM vector_queries WHERE query_id = 1) q "
            "ORDER BY similarity DESC LIMIT 100"
        ).fetchall()
        assert len(rows) == min(100, vector_db["num_vectors"])

    def test_q6_multi_category_filter(self, vector_db):
        conn = vector_db["conn"]
        rows = conn.execute(
            "SELECT v.id, v.category, array_cosine_similarity(v.embedding, q.query_vector) AS similarity "
            "FROM vectors v "
            "CROSS JOIN (SELECT query_vector FROM vector_queries WHERE query_id = 2) q "
            "WHERE v.category IN ('category_01', 'category_02', 'category_03') "
            "ORDER BY similarity DESC LIMIT 20"
        ).fetchall()
        assert len(rows) > 0
        valid_cats = {"category_01", "category_02", "category_03"}
        for _, cat, _ in rows:
            assert cat in valid_cats

    def test_embedding_data_is_unit_normalised(self, vector_db):
        import math

        conn = vector_db["conn"]
        rows = conn.execute(
            "SELECT list_sum(list_transform(embedding, lambda x: x * x)) AS sq_norm FROM vectors LIMIT 20"
        ).fetchall()
        for (sq_norm,) in rows:
            norm = math.sqrt(sq_norm)
            assert abs(norm - 1.0) < 0.01, f"Embedding not unit-normalised: ||v||={norm:.4f}"

    def test_known_exact_and_filtered_neighbors(self, tmp_path):
        import duckdb

        from benchbox.platforms.duckdb import DuckDBAdapter

        benchmark = VectorSearchBenchmark(output_dir=tmp_path, dimensions=2)
        benchmark.tables = {name: tmp_path / f"{name}.csv" for name in ("vectors", "vector_queries")}
        benchmark.tables["vectors"].write_text(
            "id|embedding|category|doc_id\n1|[1,0]|category_04|a\n2|[3,4]|category_01|b\n3|[0,1]|category_02|c\n",
            encoding="utf-8",
        )
        benchmark.tables["vector_queries"].write_text("query_id|query_vector\n1|[1,0]\n2|[0,1]\n", encoding="utf-8")
        with duckdb.connect() as conn:
            adapter = DuckDBAdapter()
            adapter.create_schema(benchmark, conn)
            adapter.load_data(benchmark, conn, tmp_path)
            for query_id, ids, scores in [
                ("Q1", [1, 2, 3], [1.0, 0.6, 0.0]),
                ("Q2", [1, 3, 2], [0.0, 2**0.5, 20**0.5]),
                ("Q3", [2], [0.6]),
                ("Q4", [1, 2, 3], [1.0, 0.6, 0.0]),
                ("Q6", [3, 2], [1.0, 0.8]),
            ]:
                rows = benchmark.execute_query(query_id, conn)
                assert [row[0] for row in rows] == ids
                assert [row[1] for row in rows] == pytest.approx(scores)


@pytest.mark.parametrize("count", [1, 9, 10, 11, 17, 99, 100])
def test_small_corpus_exact_queries_use_all_eligible_rows_up_to_limit(count, tmp_path):
    import duckdb

    benchmark = VectorSearchBenchmark(output_dir=tmp_path, dimensions=2)
    with duckdb.connect() as conn:
        conn.execute(
            "CREATE TABLE vectors AS SELECT i AS id, [1,i]::FLOAT[2] AS embedding, "
            "'category_0' || (i%4+1) AS category FROM range(1, ?) t(i)",
            [count + 1],
        )
        conn.execute(
            "CREATE TABLE vector_queries AS SELECT i AS query_id, [1,0]::FLOAT[2] AS query_vector FROM range(1,3) t(i)"
        )
        for query, limit, categories in [("Q1", 10, 4), ("Q2", 10, 4), ("Q3", 10, 1), ("Q4", 100, 4), ("Q6", 20, 3)]:
            expected = [i for i in range(1, count + 1) if i % 4 < categories][:limit]
            rows = benchmark.execute_query(query, conn)
            assert [row[0] for row in rows] == expected
            assert [row[1] for row in rows] == pytest.approx(
                [i if query == "Q2" else (1 + i * i) ** -0.5 for i in expected]
            )


class TestDuckDBHNSWIndex:
    def test_no_extension_is_an_explicit_skip(self, tmp_path):
        import duckdb

        benchmark = VectorSearchBenchmark(output_dir=tmp_path)
        with duckdb.connect(config={"extension_directory": str(tmp_path / "empty")}) as conn:
            result = benchmark.run_benchmark(conn, queries=["Q5"])
            assert result["queries"]["Q5"]["status"] == "SKIPPED"
            assert "INSTALL vss" in result["queries"]["Q5"]["skip_reason"]
            assert "vector_search" not in result
            assert not (tmp_path / "empty").exists()

    def test_short_reference_skips_only_for_a_confirmed_small_corpus(self, tmp_path):
        import duckdb

        benchmark = VectorSearchBenchmark(output_dir=tmp_path, dimensions=2)
        extension_dir = os.environ.get("DUCKDB_EXTENSION_DIRECTORY")
        with duckdb.connect(config={"extension_directory": extension_dir} if extension_dir else {}) as conn:
            if not conn.execute("SELECT installed FROM duckdb_extensions() WHERE extension_name='vss'").fetchone()[0]:
                pytest.skip("requires locally installed DuckDB VSS")
            conn.execute("CREATE TABLE vectors AS SELECT i AS id, [1,i]::FLOAT[2] AS embedding FROM range(9) t(i)")
            conn.execute("CREATE TABLE vector_queries AS SELECT 1 AS query_id, [1,0]::FLOAT[2] AS query_vector")
            result = benchmark.run_benchmark(conn, queries=["Q5"])
            assert result["queries"]["Q5"]["status"] == "SKIPPED"
            assert "found 9" in result["queries"]["Q5"]["skip_reason"]
            assert "vector_search" not in result
            conn.execute("INSERT INTO vectors VALUES (9, [1,9])")
            with (
                pytest.raises(ValueError, match="ten distinct"),
                prepare_ann(conn, benchmark.get_query("Q5"), "SELECT id, 1.0 FROM vectors LIMIT 9"),
            ):
                pytest.fail("a truncated reference must fail")

    def test_only_verified_index_plan_qualifies(self, vector_db, tmp_path):
        conn = vector_db["conn"]
        if not conn.execute(
            "SELECT count(*) FROM duckdb_extensions() WHERE extension_name='vss' AND installed"
        ).fetchone()[0]:
            pytest.skip("requires locally installed DuckDB VSS")
        benchmark = VectorSearchBenchmark(output_dir=tmp_path, dimensions=_DIM)
        exact = benchmark.get_query("Q1")
        with pytest.raises(QuerySkippedError, match="HNSW_INDEX_SCAN"), prepare_ann(conn, exact, exact):
            pytest.fail("a full scan is not ANN")
        result = benchmark.run_benchmark(conn, queries=["Q5"], iterations=2)
        metrics = result["vector_search"]
        assert metrics["operator"] == "HNSW_INDEX_SCAN"
        assert metrics["measurements"] == 2
        assert metrics["recall_probes"] == 100
        assert 0 <= metrics["min_recall_at_10"] <= metrics["recall_at_10"] <= 1
        assert metrics["table_copy_ms"] > 0
        assert metrics["index_build_ms"] > 0
        assert metrics["queries_per_second"] > 0
        assert metrics["latency_ms"]["p50"] > 0
        assert not conn.execute(
            "SELECT count(*) FROM duckdb_tables() WHERE table_name='benchbox_vector_ann'"
        ).fetchone()[0]
        assert conn.execute("SELECT getvariable('benchbox_vector_probe')").fetchone()[0] is None

    def test_index_and_exact_reference_follow_the_same_probe(self, vector_db, tmp_path):
        from benchbox.core.vector_search.ann import ann_index, load_vss
        from examples.use_cases.vector_probe_study import measure

        conn = vector_db["conn"]
        try:
            load_vss(conn)
        except QuerySkippedError as exc:
            pytest.skip(str(exc))
        benchmark = VectorSearchBenchmark(output_dir=tmp_path, dimensions=_DIM)
        candidate = benchmark.get_query("Q5")
        with ann_index(conn):
            for probe in (1, 100):
                attempt = measure(conn, candidate, probe)
                assert attempt.status == "success", attempt.reason
                expected = conn.execute(
                    "SELECT query_vector FROM vector_queries WHERE query_id = ?", [probe]
                ).fetchone()[0]
                assert conn.execute("SELECT getvariable('benchbox_vector_probe')").fetchone()[0] == expected
                indices = {row[0] for row in conn.execute(candidate).fetchall()}
                exact = conn.execute(
                    "SELECT id FROM vectors CROSS JOIN vector_queries WHERE query_id = ? "
                    "ORDER BY array_cosine_distance(embedding, query_vector) LIMIT 10",
                    [probe],
                ).fetchall()
                assert attempt.measurement.recall_at_10 == len(indices.intersection(row[0] for row in exact)) / 10

    def test_partial_overlap_round_trips_in_export(self, tmp_path):
        from benchbox.core.results.loader import reconstruct_benchmark_results
        from benchbox.core.results.schema import build_result_payload

        probe = AnnProbe("Q5", list(range(10)))
        score = probe.score([(i, 1 - i / 20) for i in range(3, 13)])
        benchmark = VectorSearchBenchmark(output_dir=tmp_path)
        benchmark.ann_metrics = ann_metrics(
            [0.002], AnnProbe("Q5", probe.reference, probe_recalls=lambda: [score] * 100)
        )
        result = benchmark.create_enhanced_benchmark_result(
            platform="duckdb",
            query_results=[
                {"query_id": "Q5", "status": "SUCCESS", "execution_time_seconds": 0.002, "rows_returned": 10}
            ],
        )
        payload = build_result_payload(result)
        evidence = payload["benchmark"]["vector_search"]
        assert evidence["recall_at_10"] == pytest.approx(0.7)
        assert evidence["queries_per_second"] == 500
        assert evidence["latency_ms"]["p50"] == 2
        assert reconstruct_benchmark_results(payload).vector_search == evidence
        assert benchmark.create_enhanced_benchmark_result(platform="duckdb", query_results=[]).vector_search is None
        payload["version"] = payload["result_schema_version"] = "2.12"
        with pytest.raises(ValueError, match="benchmark.vector_search requires schema version 2.13"):
            reconstruct_benchmark_results(payload)

    @pytest.mark.parametrize(
        ("platform", "keeps_q5"),
        [("DuckDB", True), ("DuckLake", True), ("MotherDuck", False), ("GizmoSQL", False), ("pg_duckdb", False)],
    )
    def test_only_duckdb_adapters_receive_the_indexed_probe(self, platform, keeps_q5, tmp_path):
        from types import SimpleNamespace

        from benchbox import VectorSearch
        from benchbox.platforms.duckdb import DuckDBAdapter

        benchmark = VectorSearch(output_dir=tmp_path)
        adapter = SimpleNamespace(platform_name=platform, get_target_dialect=lambda: "duckdb")
        queries = DuckDBAdapter._filter_queries(adapter, benchmark.get_queries(), benchmark, "vector_search", {})
        assert ("Q5" in queries) is keeps_q5
        assert {"Q1", "Q2", "Q3", "Q4", "Q6"} <= set(queries)

    @pytest.mark.parametrize(
        "rows", [[], [(0, 0.5)] * 10, [(i, 1.5) for i in range(10)], [(i, float("nan")) for i in range(10)]]
    )
    def test_invalid_candidates_never_get_a_score(self, rows):
        with pytest.raises(ValueError, match="Q5"):
            AnnProbe("Q5", list(range(10))).score(rows)


class TestRecallAtK:
    def test_recall_metric_perfect_agreement(self, vector_db):
        from benchbox.core.vector_search.metrics import recall_at_k

        conn = vector_db["conn"]
        rows = conn.execute(
            "SELECT v.id "
            "FROM vectors v "
            "CROSS JOIN (SELECT query_vector FROM vector_queries WHERE query_id = 1) q "
            "ORDER BY array_cosine_similarity(v.embedding, q.query_vector) DESC "
            "LIMIT 10"
        ).fetchall()
        ids = [r[0] for r in rows]
        assert recall_at_k(ids, ids, k=10) == 1.0

    def test_recall_metric_no_overlap(self, vector_db):
        from benchbox.core.vector_search.metrics import recall_at_k

        conn = vector_db["conn"]
        exact_rows = conn.execute("SELECT id FROM vectors ORDER BY id ASC LIMIT 10").fetchall()
        ann_rows = conn.execute("SELECT id FROM vectors ORDER BY id DESC LIMIT 10").fetchall()
        exact_ids = [r[0] for r in exact_rows]
        ann_ids = [r[0] for r in ann_rows]

        if not set(exact_ids) & set(ann_ids):
            assert recall_at_k(exact_ids, ann_ids, k=10) == 0.0

    def test_recall_at_different_k_values(self, vector_db):
        from benchbox.core.vector_search.metrics import recall_at_k

        conn = vector_db["conn"]
        gt_rows = conn.execute(
            "SELECT v.id "
            "FROM vectors v "
            "CROSS JOIN (SELECT query_vector FROM vector_queries WHERE query_id = 1) q "
            "ORDER BY array_cosine_similarity(v.embedding, q.query_vector) DESC "
            "LIMIT 100"
        ).fetchall()
        gt_ids = [r[0] for r in gt_rows]

        ann_rows = conn.execute(
            "SELECT v.id "
            "FROM vectors v "
            "CROSS JOIN (SELECT query_vector FROM vector_queries WHERE query_id = 1) q "
            "ORDER BY array_cosine_similarity(v.embedding, q.query_vector) DESC "
            "LIMIT 10"
        ).fetchall()
        ann_ids = [r[0] for r in ann_rows]

        for k in (1, 5, 10):
            r = recall_at_k(gt_ids, ann_ids, k=k)
            assert 0.0 <= r <= 1.0, f"recall@{k}={r} out of range"
