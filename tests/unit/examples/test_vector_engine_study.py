from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from benchbox.core.query_catalog_base import QuerySkippedError
from benchbox.core.vector_search.pgvector import verify_pgvector_reference, verify_pgvector_scan
from examples.use_cases.vector_engine_study import Comparison, EngineRun, Lookup, Plan

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _comparison(count: int) -> Comparison:
    plan = Plan(probes=count, passes=2, seed=42, dimensions=64, scale=0.001)
    batches = [
        [
            Lookup(
                probe=probe,
                exact_ids=list(range(10)),
                candidate_ids=list(range(2, 12)),
                exact_ms=1.5,
                indexed_ms=float(index + 1),
            )
            for index, probe in enumerate(order)
        ]
        for order in plan.orders()
    ]
    duck = EngineRun(
        backend="duckdb",
        operator="HNSW_INDEX_SCAN",
        engine_version="2.0.1",
        extension_version="3685131eac",
        sql_digest="a" * 64,
        copy_ms=12.0,
        build_ms=600.0,
        passes=batches,
    )
    pg = duck.model_copy(
        deep=True, update={"backend": "postgresql", "operator": "Index Scan", "extension_version": "0.8.7"}
    )
    return Comparison(
        plan=plan,
        duckdb=duck,
        postgresql=pg,
        vectors=1986,
        data_identity="c" * 64,
        benchbox_version="0.6.0",
        datagen_version="0.4.5",
    )


@pytest.mark.parametrize("count", [1, 19, 20, 99, 100])
def test_only_distinct_first_pass_lookups_qualify_for_tails(count):
    restored = Comparison.model_validate_json(_comparison(count).model_dump_json())
    summary = restored.postgresql.summary()
    first = summary["first_pass"]
    assert first["recall_at_10"] == pytest.approx(0.8)
    assert first["serial_qps"] == pytest.approx(2000 / (count + 1))
    assert (first["p95_ms"] is not None) == (count >= 20)
    assert first["p99_ms"] == (99 if count == 100 else None)
    assert summary["repeats"]["p95_ms"] is summary["repeats"]["p99_ms"] is None


def test_mismatched_ground_truth_and_missing_probes_are_not_comparable():
    report = _comparison(20)
    first = report.postgresql.passes[0]
    first[0].exact_ids[0] = 20
    with pytest.raises(ValueError, match="Different reference"):
        Comparison.model_validate_json(report.model_dump_json())
    first.pop(0)
    with pytest.raises(ValueError, match="probe schedule"):
        Comparison.model_validate_json(report.model_dump_json())


@pytest.mark.parametrize(
    "change", [{"Node Type": "Seq Scan"}, {"Index Name": "other"}, {"Order By": "embedding <-> $0"}]
)
def test_pgvector_requires_the_intended_index_and_metric(change):
    connection = MagicMock()
    scan = {
        "Node Type": "Index Scan",
        "Relation Name": "benchbox_vector_ann",
        "Index Name": "benchbox_vector_hnsw",
        "Order By": "embedding <=> $0",
    }
    connection.execute.return_value.fetchone.return_value = ([{"Plan": {"Plans": [scan | change]}}],)
    with pytest.raises(QuerySkippedError):
        verify_pgvector_scan(connection, "SELECT 1")


def test_pgvector_rejects_an_indexed_reference():
    connection = MagicMock()
    connection.execute.return_value.fetchone.return_value = (
        [{"Plan": {"Relation Name": "vectors", "Index Name": "external"}}],
    )
    with pytest.raises(ValueError, match="index-free"):
        verify_pgvector_reference(connection, "SELECT 1")
