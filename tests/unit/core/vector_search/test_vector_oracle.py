from __future__ import annotations

from dataclasses import replace

import pytest

from benchbox.core.vector_search.ann import AnnProbe, reference_ids
from benchbox.core.vector_search.benchmark import VectorSearchBenchmark
from benchbox.core.vector_search.oracle import exact_neighbors
from benchbox.core.vector_search.workload import QUERIES

pytestmark = [pytest.mark.unit, pytest.mark.fast]

VECTORS = [(1, [1, 0], "category_04"), (2, [3, 4], "category_01"), (3, [0, 1], "category_02")]


@pytest.mark.parametrize("count", [1, 9, 10, 11, 17, 99, 100])
def test_exact_and_recall_boundaries(count, tmp_path):
    import duckdb

    from benchbox.core.query_catalog_base import QuerySkippedError

    benchmark = VectorSearchBenchmark(dimensions=2, output_dir=tmp_path)
    with duckdb.connect() as connection:
        connection.execute(
            "CREATE TABLE vectors AS SELECT i AS id, [1, i]::FLOAT[2] AS embedding, "
            "CASE WHEN i % 2 = 1 THEN 'category_01' ELSE 'category_04' END AS category FROM range(?) t(i)",
            [count],
        )
        connection.execute(
            "CREATE TABLE vector_queries AS SELECT * FROM (VALUES (1, [1,0]::FLOAT[2]), (2, [0,1]::FLOAT[2])) "
            "AS q(query_id, query_vector)"
        )
        vectors = connection.execute("SELECT * FROM vectors").fetchall()
        for key, query in QUERIES.items():
            if not query.indexed:
                truth = exact_neighbors(query, vectors, [1, 0] if query.probe_id == 1 else [0, 1])
                truth.verify(benchmark.execute_query(key, connection))
        rows = benchmark.execute_query("Q1", connection)
        if count < 10:
            with pytest.raises(QuerySkippedError, match=f"found {count}"):
                reference_ids(connection, rows)
        else:
            exact = reference_ids(connection, rows)
            assert exact == list(range(10))
            with pytest.raises(ValueError, match="ten distinct"):
                AnnProbe("Q5", exact).score(rows[:-1])


def test_non_unit_vectors_distinguish_cosine_and_euclidean_distance():
    cosine = exact_neighbors(QUERIES["Q1"], VECTORS, [1, 0])
    distance = exact_neighbors(QUERIES["Q2"], VECTORS, [1, 0])
    assert cosine.ordered == [1, 2, 3]
    assert cosine.scores[2] == pytest.approx(0.6)
    assert distance.ordered == [1, 3, 2]
    with pytest.raises(ValueError, match="score"):
        distance.verify([(1, 0), (3, 2), (2, 20)])


@pytest.mark.parametrize(
    "rows,reason",
    [
        ([(1, 1)], "number"),
        ([(1, 1), (1, 1)], "Duplicate"),
        ([(1, 1), (3, 0)], "rank"),
        ([(1, 1), (2, float("nan"))], "score"),
        ([(1, 1), (4, 0.6)], "Ineligible"),
    ],
)
def test_sorted_but_incorrect_results_fail(rows, reason):
    reference = exact_neighbors(replace(QUERIES["Q1"], k=2), VECTORS, [1, 0])
    with pytest.raises(ValueError, match=reason):
        reference.verify(rows)


def test_cutoff_ties_are_valid_exact_answers_but_ambiguous_for_recall():
    reference = exact_neighbors(replace(QUERIES["Q1"], k=1), VECTORS + [(4, [3, 0], "category_01")], [1, 0])
    reference.verify([(4, 1)])
    reference.verify([(1, 1)])
    with pytest.raises(ValueError, match="tied cutoff"):
        reference.unambiguous_ids()


def test_equal_score_does_not_allow_a_filter_leak():
    filtered = exact_neighbors(QUERIES["Q3"], VECTORS + [(4, [1, 0], "category_01")], [1, 0])
    with pytest.raises(ValueError, match="Ineligible"):
        filtered.verify([(1, 1), (2, 0.6)])
    empty = exact_neighbors(QUERIES["Q6"], VECTORS[:1], [0, 1])
    assert empty.ordered == []
    with pytest.raises(ValueError, match="number"):
        empty.verify([(1, 0)])


@pytest.mark.parametrize("embedding", [[1], [float("inf"), 0], [0, 0]])
def test_invalid_cosine_reference_is_never_scored(embedding):
    with pytest.raises(ValueError):
        exact_neighbors(QUERIES["Q1"], [(1, embedding, "category_04")], [1, 0])
