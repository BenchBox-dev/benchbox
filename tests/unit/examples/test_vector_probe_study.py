import pytest

from examples.use_cases.vector_probe_study import Attempt, Measurement, Plan, Study

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def study(probes=2, passes=2):
    plan = Plan(probes=probes, passes=passes, seed=21, dimensions=128, scale=0.01)
    orders = plan.orders()
    return Study(
        kind="vector-probes-v1",
        plan=plan,
        protocol="paired-exact-then-hnsw-one-connection",
        data_seed=42,
        data_identity="identity",
        sql_identity="queries",
        vectors=10000,
        source_bytes=1024,
        benchbox_version="0.6.0",
        duckdb_version="2.0.1",
        datagen_version="0.4.5",
        vss_version="local",
        threads=1,
        copy_ms=10,
        build_ms=100,
        skipped=None,
        passes=[
            [
                Attempt(
                    probe=i,
                    status="success",
                    measurement=Measurement(
                        operator="HNSW_INDEX_SCAN",
                        exact_ms=5,
                        indexed_ms=index + 1,
                        recall_at_10=0.9 if index == 0 else 0.5,
                    ),
                )
                for i in order
            ]
            for index, order in enumerate(orders)
        ],
    )


@pytest.mark.parametrize("probes", [1, 20, 100])
def test_orders_cover_the_same_cohort_once_per_pass(probes):
    result = study(probes)
    restored = Study.model_validate_json(result.model_dump_json())
    first, second = restored.plan.orders()
    assert set(first) == set(second)
    assert len(set(first)) == probes
    if probes == 1:
        assert first == [1]
    else:
        assert first != second
    if probes == 100:
        assert sorted(first) == list(range(1, 101))
    summary = restored.summary()
    assert summary["first_pass"]["recall_at_10"] == pytest.approx(0.9)
    assert summary["repeats"]["serial_qps"] == 500
    assert summary["repeats"]["p99_ms"] is None
    assert summary["first_pass"]["p95_ms"] == (1 if probes >= 20 else None)
    assert summary["first_pass"]["p99_ms"] == (1 if probes == 100 else None)
    assert summary["per_probe"][first[0]]["recall_at_10"] == pytest.approx(0.7)
    assert summary["missing_probes"] == []
    result.require_match(restored)


@pytest.mark.parametrize("status", ["skipped", "failed"])
def test_non_measurements_are_visible_but_never_averaged(status):
    value = study()
    first = value.passes[0][0]
    value.passes[0][0] = Attempt(probe=first.probe, status=status, reason="no result")
    restored = Study.model_validate_json(value.model_dump_json())
    summary = restored.summary()
    assert summary["attempts"] == 4 and summary["successes"] == 3
    assert summary["missing_probes"] == [first.probe]
    assert summary["per_probe"][first.probe]["recall_at_10"] == 0.5
    with pytest.raises(ValueError, match="Incomplete"):
        restored.require_match(study())
    with pytest.raises(ValueError, match="successful"):
        Attempt(probe=1, status=status, reason="no result", measurement=first.measurement)


def test_duplicate_probes_and_workload_drift_are_rejected():
    baseline = study()
    current = study()
    current.data_identity = "unrelated"
    with pytest.raises(ValueError, match="differ"):
        baseline.require_match(current)
    with pytest.raises(ValueError, match="differ"):
        baseline.require_match(study(probes=1))
    current.passes[1][0] = current.passes[1][1]
    with pytest.raises(ValueError, match="scheduled"):
        Study.model_validate_json(current.model_dump_json())


@pytest.mark.parametrize("count", [0, 101])
def test_probe_count_must_fit_the_generated_set(count):
    with pytest.raises(ValueError, match="probes"):
        study(probes=count)


def test_distinct_probe_latencies_use_nearest_rank_and_query_time_only():
    value = study(100, 1)
    for index, attempt in enumerate(value.passes[0], 1):
        assert attempt.measurement is not None
        attempt.measurement.indexed_ms = index
        attempt.measurement.recall_at_10 = (index % 10) / 10
    first = Study.model_validate_json(value.model_dump_json()).summary()["first_pass"]
    assert first["recall_at_10"] == pytest.approx(0.45)
    assert first["serial_qps"] == pytest.approx(100000 / 5050)
    assert (first["p50_ms"], first["p95_ms"], first["p99_ms"]) == (50, 95, 99)


def test_pairs_exact_truth_with_the_selected_probe():
    import duckdb

    from benchbox.core.vector_search.ann import AnnProbe, reference_ids
    from benchbox.core.vector_search.queries import exact_cosine_query

    with duckdb.connect() as conn:
        conn.execute("CREATE TABLE vectors AS SELECT i AS id, [1,i]::FLOAT[2] AS embedding FROM range(-10,10) t(i)")
        conn.execute(
            "CREATE TABLE vector_queries AS SELECT i AS query_id, [0,3-2*i]::FLOAT[2] AS query_vector FROM range(1,3) t(i)"
        )
        candidate = "SELECT id, 1.0 FROM vectors WHERE id >= 0"
        rows = conn.execute(candidate).fetchall()
        scores = []
        for probe in (1, 2):
            ids = reference_ids(conn, conn.execute(exact_cosine_query(probe)).fetchall())
            scores.append(AnnProbe(candidate, ids).score(rows))
        assert scores == [1.0, 0.0]


def test_no_extension_means_no_lookup_statistics(tmp_path, monkeypatch):
    import sys

    from examples.use_cases.vector_probe_study import main

    pytest.importorskip("benchbox_datagen")
    output = tmp_path / "unavailable.json"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("DUCKDB_EXTENSION_DIRECTORY", raising=False)
    monkeypatch.setattr(
        sys, "argv", ["study", str(output), "--scale", "0.001", "--dimensions", "1536", "--probes", "2"]
    )
    main()
    study_result = Study.model_validate_json(output.read_bytes())
    assert study_result.skipped and "VSS" in study_result.skipped
    assert study_result.vectors == 81
    assert study_result.build_ms is None and study_result.copy_ms is None
    summary = study_result.summary()
    assert summary["first_pass"] is None and summary["repeats"] is None
    assert summary["attempts"] == 0 and summary["requested"] == 4
    assert len(summary["missing_probes"]) == 2
