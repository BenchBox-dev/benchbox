from __future__ import annotations

import duckdb
import pytest

from examples.use_cases.vector_results import summarize
from examples.use_cases.vector_search import check_filter

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_filter_checks_membership_even_when_fewer_than_k_are_eligible():
    with duckdb.connect() as connection:
        connection.execute("CREATE TABLE vectors AS SELECT * FROM (VALUES (1, 'a'), (2, 'b')) t(id, category)")
        check_filter(connection, [1], ["a"], 10)
        check_filter(connection, [], ["c"], 10)
        with pytest.raises(ValueError, match="eligible"):
            check_filter(connection, [2], ["a"], 10)
        with pytest.raises(ValueError, match="eligible"):
            check_filter(connection, [], ["a"], 10)


@pytest.fixture
def bundle():
    return {
        "platform": {"name": "DuckDB"},
        "benchmark": {
            "id": "vector_search",
            "scale_factor": 0.01,
            "query_revisions": {"Q5": "duckdb-hnsw"},
            "vector_search": {
                "measurements": 1,
                "operator": "HNSW_INDEX_SCAN",
                "probe_id": 1,
                "recall_at_10": 0.7,
                "queries_per_second": 500,
                "latency_ms": {"p50": 2},
            },
        },
        "queries": [
            {"id": "1", "status": "SUCCESS", "run_type": "warmup", "ms": 1},
            {"id": "1", "status": "SUCCESS", "run_type": "measurement", "ms": 5},
            {"id": "5", "status": "SUCCESS", "run_type": "measurement", "ms": 2},
        ],
    }


def test_ratio_uses_only_measurements_and_verified_revision(bundle, capsys):
    summarize(bundle)
    report = capsys.readouterr().out
    assert "70.0%" in report and "2.50" in report
    del bundle["benchmark"]["query_revisions"]
    summarize(bundle)
    assert "p50 ratio" not in capsys.readouterr().out


def test_skipped_search_has_no_recall_and_inconsistent_counts_fail(bundle, capsys):
    bundle["queries"][-1]["status"] = "SKIPPED"
    with pytest.raises(ValueError, match="disagree"):
        summarize(bundle)
    del bundle["benchmark"]["vector_search"]
    summarize(bundle)
    report = capsys.readouterr().out
    assert "SKIPPED" in report and "recall@10" not in report and "p50 ratio" not in report
