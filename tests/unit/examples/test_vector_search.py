from __future__ import annotations

from copy import deepcopy
from decimal import Decimal

import duckdb
import pytest

from benchbox.utils.datagen_version import compute_datagen_identity_hash
from examples.use_cases.vector_results import compare_recall, summarize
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


@pytest.fixture
def paired(bundle):
    bundle["benchmark"].update(
        dimensions=128,
        test_type="power",
        data_generator_backend="benchbox-datagen",
        data_generator_backend_version="0.4.4",
        data_generation_version=1,
        data_generation_hash=compute_datagen_identity_hash(
            "vector_search",
            {"options": {"dimensions": 128}},
            backend="benchbox-datagen",
            backend_version="0.4.4",
            scale_factor=0.01,
        ),
    )
    bundle["benchmark"]["vector_search"].update(measurements=10, recall_at_10=0.8)
    bundle["platform"].update(
        engine_version="1.5.5", config={"thread_limit": 8, "memory_limit": "8GB", "result_cache_enabled": False}
    )
    bundle.update(
        environment={"cpu_model": "M4", "arch": "arm64", "os": "Darwin", "memory_gb": 16},
        config={"mode": "sql", "phases": ["power"]},
        execution={"tuning_mode": "notuning"},
        run={"iterations": 10, "timing_method": 2, "streams": 4},
        export={"benchbox_version": "0.6.0"},
    )
    bundle["queries"] = [dict(row, iter=i) for i in range(1, 11) for row in bundle["queries"][1:]]
    candidate = deepcopy(bundle)
    candidate["platform"]["engine_version"] = "2.0.1"
    return bundle, candidate


@pytest.mark.parametrize(("recall", "expected"), [(0.8, 0), (0.75, 0), (0.74, 3)])
def test_recall_loss_uses_an_inclusive_absolute_tolerance(paired, recall, expected):
    baseline, candidate = paired
    candidate["benchmark"]["vector_search"]["recall_at_10"] = recall
    assert compare_recall(baseline, candidate, Decimal("0.05")) == expected


def test_incomplete_or_incompatible_pairs_do_not_pass(paired):
    baseline, candidate = paired
    for section, key, value in [
        ("platform", "config", {"thread_limit": 1, "memory_limit": "8GB", "result_cache_enabled": False}),
        ("benchmark", "query_revisions", {}),
        ("benchmark", "vector_search", None),
        ("benchmark", "scale_factor", 0.1),
    ]:
        changed = deepcopy(candidate)
        changed[section][key] = value
        assert compare_recall(baseline, changed, Decimal("0.05")) == 4
    candidate["queries"][0]["iter"] = 2
    with pytest.raises(ValueError, match="iteration coverage"):
        compare_recall(baseline, candidate, Decimal("0.05"))
    candidate["queries"].pop(0)
    assert compare_recall(baseline, candidate, Decimal("0.05")) == 4


def test_recall_over_different_probe_counts_is_incomparable(paired):
    baseline, candidate = paired
    candidate["benchmark"]["vector_search"].update(
        recall_probes=100, min_recall_at_10=0.3, table_copy_ms=1, index_build_ms=2
    )
    assert compare_recall(baseline, candidate, Decimal("0.05")) == 4


@pytest.mark.parametrize("section", ["execution", "config"])
def test_recorded_run_seeds_must_match(paired, section):
    baseline, candidate = paired
    baseline[section]["seed"] = 42
    candidate[section]["seed"] = 43
    assert compare_recall(baseline, candidate, Decimal("0.05")) == 4


def test_generation_seed_recorded_on_only_one_side_is_incomparable(paired):
    baseline, candidate = paired
    baseline["benchmark"]["data_generation_seed"] = 42
    assert compare_recall(baseline, candidate, Decimal("0.05")) == 4
    candidate["benchmark"]["data_generation_seed"] = 43
    with pytest.raises(ValueError, match="dataset"):
        compare_recall(baseline, candidate, Decimal("0.05"))


def test_width_must_match_the_recorded_data_identity(paired):
    baseline, candidate = paired
    candidate["benchmark"]["dimensions"] = 64
    with pytest.raises(ValueError, match="dataset"):
        compare_recall(baseline, candidate, Decimal("0.05"))


@pytest.mark.parametrize(("times", "expected"), [([1, 9], "1.000"), ([1, 9, 3], "3.000")])
def test_summary_uses_nearest_rank_for_even_and_odd_samples(bundle, times, expected, capsys):
    bundle["queries"] = [dict(bundle["queries"][1], ms=ms) for ms in times]
    del bundle["benchmark"]["vector_search"]
    summarize(bundle)
    assert f"p50 {expected} ms" in capsys.readouterr().out
