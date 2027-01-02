from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from benchbox.cli.commands.compare import (
    _check_regression,
    _format_html_comparison,
    _format_markdown_comparison,
    _format_text_comparison,
)
from benchbox.core.analysis.comparison import PlatformComparison
from benchbox.core.results.analytics import detect_regressions
from benchbox.core.results.exporter import ResultExporter
from benchbox.core.results.loader import reconstruct_benchmark_results
from benchbox.core.results.query_workload_policy import (
    CLICKBENCH_Q43_QUERY_ID,
    CLICKBENCH_Q43_REVISION_LIMIT_OFFSET,
    CLICKBENCH_Q43_REVISION_UNPAGINATED,
    VECTOR_SEARCH_Q5_QUERY_ID,
    VECTOR_SEARCH_Q5_REVISION_EXACT_SCAN,
    VECTOR_SEARCH_Q5_REVISION_HNSW,
    bundle_query_workload_tag,
    current_query_revisions,
    effective_query_revisions,
    find_query_revision_transitions,
    find_results_query_revision_transitions,
)
from benchbox.core.results.schema import build_result_payload
from benchbox.core.runner.runner import _attach_query_revisions
from tests.fixtures.result_dict_fixtures import make_benchmark_results, make_v2_result_dict

pytestmark = [pytest.mark.unit, pytest.mark.fast]

GEN = {"data_generation_version": 1, "data_generation_hash": "a" * 64}


def _clickbench_bundle(
    *,
    query_revisions: dict[str, str] | None = None,
    q1_ms: float = 10.0,
    q43_ms: float = 20.0,
    q43_id: str = "43",
    timestamp: str = "2026-12-03T12:00:00",
    platform: str = "DuckDB",
) -> dict:
    bundle = make_v2_result_dict(
        benchmark_id="clickbench",
        benchmark_name="ClickBench",
        platform=platform,
        scale_factor=1.0,
        timestamp=timestamp,
        queries=[
            {"id": "1", "ms": q1_ms, "rows": 1, "status": "SUCCESS", "run_type": "measurement", "iter": 1, "stream": 0},
            {
                "id": q43_id,
                "ms": q43_ms,
                "rows": 0 if query_revisions else 22,
                "status": "SUCCESS",
                "run_type": "measurement",
                "iter": 1,
                "stream": 0,
            },
        ],
    )
    bundle["benchmark"].update(GEN)
    if query_revisions is not None:
        bundle["benchmark"]["query_revisions"] = dict(query_revisions)
    return bundle


def test_clickbench_results_carry_query_revisions_through_payload_and_loader():
    result = _attach_query_revisions(make_benchmark_results(benchmark_id="clickbench", benchmark_name="ClickBench"))
    expected = {CLICKBENCH_Q43_QUERY_ID: CLICKBENCH_Q43_REVISION_LIMIT_OFFSET}
    assert result.query_revisions == expected
    payload = build_result_payload(result)
    assert payload["benchmark"]["query_revisions"] == expected
    assert reconstruct_benchmark_results(payload).query_revisions == expected


def test_vector_search_separates_exact_and_hnsw_q5_results():
    result = _attach_query_revisions(
        make_benchmark_results(benchmark_id="vector_search", benchmark_name="Vector Search", platform="DuckDB")
    )
    expected = {VECTOR_SEARCH_Q5_QUERY_ID: VECTOR_SEARCH_Q5_REVISION_HNSW}
    assert result.query_revisions == expected
    payload = build_result_payload(result)
    assert reconstruct_benchmark_results(payload).query_revisions == expected

    del payload["benchmark"]["query_revisions"]
    assert effective_query_revisions(payload) == (
        {VECTOR_SEARCH_Q5_QUERY_ID: VECTOR_SEARCH_Q5_REVISION_EXACT_SCAN},
        True,
    )


def test_exported_vector_ids_separate_only_changed_q5_timings(tmp_path):
    def save(name, elapsed, indexed):
        result = make_benchmark_results(
            benchmark_id="vector_search",
            benchmark_name="Vector Search",
            platform="DuckDB",
            total_queries=2,
            successful_queries=2,
            query_results=[
                {
                    "query_id": query,
                    "status": "SUCCESS",
                    "execution_time_seconds": seconds,
                    "rows_returned": 10,
                    "run_type": "measurement",
                }
                for query, seconds in (("Q1", 0.01), ("Q5", elapsed))
            ],
        )
        payload = build_result_payload(_attach_query_revisions(result))
        payload["benchmark"].update(GEN)
        if not indexed:
            del payload["benchmark"]["query_revisions"]
        path = tmp_path / f"{name}.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    baseline = save("old", 0.005, False)
    current = save("current", 0.05, True)
    exporter = ResultExporter(output_dir=tmp_path, anonymize=False)
    report = exporter.compare_results(baseline, current)
    assert [q["query_id"] for q in report["query_comparisons"]] == ["1"]
    assert report["incomparable_queries"][0]["query_id"] == "5"
    assert "Q5" in report["generation_compatibility"]["warning"]
    assert report["performance_changes"]["total_execution_time"]["change_percent"] == 0
    assert not _check_regression(report, 0.10)
    assert PlatformComparison.from_files([baseline, current]).validate().common_queries == ["1"]
    trend = detect_regressions(tmp_path, platform="DuckDB", benchmark="vector_search", threshold_percent=10)
    assert trend["regressions"] == []
    assert trend["summary"]["total_queries"] == 1
    assert len(trend["separated_queries"]) == 1

    indexed = save("indexed", 0.005, True)
    comparable = exporter.compare_results(indexed, current)
    assert {q["query_id"] for q in comparable["query_comparisons"]} == {"1", "5"}
    assert _check_regression(comparable, 0.10)


@pytest.mark.parametrize("mode,keys", [("dataframe", ("Q6v1", "Q19v1")), ("sql", ("5_v1",)), ("sql", ())])
def test_unchanged_havoc_runs_keep_the_historical_cohort(mode, keys):
    result = make_benchmark_results(
        benchmark_id="tpchavoc", execution_metadata={"mode": mode}, query_results=[{"query_id": key} for key in keys]
    )
    assert _attach_query_revisions(result).query_revisions is None


def test_havoc_comparison_excludes_only_changed_sql_variants(tmp_path):
    keys = ("6_v10", "19_v1", "1_v7", "5_v1")
    result = make_benchmark_results(benchmark_id="tpchavoc", query_results=[{"query_id": key} for key in keys])
    assert set(_attach_query_revisions(result).query_revisions) == {"6_v10", "19_v1", "1_v7"}
    bundle = make_v2_result_dict(
        benchmark_id="tpchavoc",
        benchmark_name="TPC-Havoc",
        queries=[
            {"id": key, "ms": 10.0, "rows": 1, "status": "SUCCESS", "run_type": "measurement", "iter": 1, "stream": 0}
            for key in keys
        ],
    )
    bundle["benchmark"].update(GEN)
    baseline, current = tmp_path / "old.json", tmp_path / "new.json"
    baseline.write_text(json.dumps(bundle))
    bundle["benchmark"]["query_revisions"] = result.query_revisions
    current.write_text(json.dumps(bundle))
    exporter = ResultExporter(output_dir=tmp_path, anonymize=False)
    mixed = exporter.compare_results(baseline, current)
    assert [q["query_id"] for q in mixed["query_comparisons"]] == ["5_v1"]
    same = exporter.compare_results(current, current)
    assert {q["query_id"] for q in same["query_comparisons"]} == set(keys)


def _havoc_bundle(*keys, platform="DuckDB", timestamp="2026-12-03T12:00:00"):
    result = make_benchmark_results(benchmark_id="tpchavoc", query_results=[{"query_id": key} for key in keys])
    bundle = make_v2_result_dict(
        benchmark_id="tpchavoc",
        benchmark_name="TPC-Havoc",
        platform=platform,
        timestamp=timestamp,
        queries=[
            {"id": key, "ms": 10.0, "rows": 1, "status": "SUCCESS", "run_type": "measurement", "iter": 1, "stream": 0}
            for key in keys
        ],
    )
    bundle["benchmark"].update(GEN, query_revisions=_attach_query_revisions(result).query_revisions)
    return bundle


@pytest.mark.parametrize("left,right", [("6_v1", "19_v1"), ("19_v1", "6_v1")])
@pytest.mark.parametrize("overlap", [False, True])
def test_havoc_subsets_report_missing_coverage_not_transitions(tmp_path, left, right, overlap):
    old = _havoc_bundle(left, *(["Q6v2"] if overlap else []))
    new = _havoc_bundle(right, *(["6_v2"] if overlap else []), timestamp="2026-12-03T13:00:00")
    new["queries"][0]["ms"] = 500
    baseline, current = tmp_path / "old.json", tmp_path / "new.json"
    baseline.write_text(json.dumps(old))
    current.write_text(json.dumps(new))
    exporter = ResultExporter(output_dir=tmp_path, anonymize=False)
    comparison = exporter.compare_results(baseline, current)
    assert not comparison.get("incomparable_queries")
    assert [q["query_id"] for q in comparison["query_comparisons"]] == (["6_v2"] if overlap else [])
    assert [q["query_id"] for q in comparison["missing_queries"]] == [left]
    assert comparison["current_only_queries"] == [right]
    assert not comparison["generation_compatibility"]["warning"]
    meta = SimpleNamespace(benchmark_name="TPC-Havoc", platform="DuckDB", scale_factor=1.0)
    for report in (
        _format_text_comparison(comparison, meta, meta, show_all=True),
        _format_markdown_comparison(comparison, meta, meta, show_all=True),
        _format_html_comparison(comparison, meta, meta),
        Path(exporter.export_comparison_report(comparison, tmp_path / "report.html")).read_text(encoding="utf-8"),
    ):
        assert left in report and right in report
        assert "from baseline" in report and "from current run" in report
        assert "Workload transition" not in report
    history = detect_regressions(tmp_path, benchmark="tpchavoc")
    assert set(history["missing_queries"]) == {left, right}
    assert history["summary"]["total_runtime_delta_percent"] == (0 if overlap else None)
    assert not history.get("separated_queries")
    new["platform"]["name"] = "DataFusion"
    current.write_text(json.dumps(new))
    platforms = PlatformComparison.from_files([baseline, current])
    validation = platforms.validate()
    assert validation.is_valid == overlap
    if overlap:
        report = platforms.compare()
        assert list(report.query_comparisons) == ["6_v2"]
        assert not report.metadata.get("workload_transitions")
    else:
        assert "No common queries found across all platforms" in validation.errors


def test_havoc_revisions_require_known_absence_to_rule_out_historical_changes():
    keys = {f"{q}_v{v}" for q in (6, 19) for v in range(1, 11)} | {"1_v7"}
    modern = _havoc_bundle(*sorted(keys))
    historical = _havoc_bundle("Q6v1")
    del historical["benchmark"]["query_revisions"]
    assert set(find_query_revision_transitions(historical, modern)) == {"6_v1"}
    assert set(find_query_revision_transitions(modern, historical)) == {"6_v1"}
    loaded = reconstruct_benchmark_results(modern)
    legacy = SimpleNamespace(benchmark_id="tpchavoc", per_query_timings=[{"query_id": "Q19v10"}])
    assert set(find_results_query_revision_transitions([loaded, legacy])) == {"19_v10"}
    del historical["queries"]
    del legacy.per_query_timings
    assert set(find_query_revision_transitions(historical, modern)) == keys
    assert set(find_results_query_revision_transitions([legacy, loaded])) == keys


def test_non_clickbench_results_do_not_stamp_query_revisions():
    result = _attach_query_revisions(make_benchmark_results(benchmark_id="tpch", benchmark_name="TPC-H"))
    assert result.query_revisions is None
    assert "query_revisions" not in build_result_payload(result)["benchmark"]
    assert current_query_revisions("ssb") is None


def test_unmarked_historical_clickbench_bundle_infers_unpaginated_q43():
    historical = _clickbench_bundle(query_revisions=None)
    revisions, inferred = effective_query_revisions(historical)
    assert revisions == {CLICKBENCH_Q43_QUERY_ID: CLICKBENCH_Q43_REVISION_UNPAGINATED}
    assert inferred is True


def test_real_corpus_clickbench_bundle_stays_readable_and_inferred_pre_transition():
    corpus_bundle = (
        Path(__file__).resolve().parents[4]
        / "results-data"
        / "bundles"
        / "clickbench_sf1_duckdb_sql_20260829_214129_1d33783f.json"
    )
    if not corpus_bundle.exists():
        pytest.skip("historical corpus bundle not present")
    payload = json.loads(corpus_bundle.read_text(encoding="utf-8"))
    revisions, inferred = effective_query_revisions(payload)
    assert revisions == {CLICKBENCH_Q43_QUERY_ID: CLICKBENCH_Q43_REVISION_UNPAGINATED}
    assert inferred is True


@pytest.mark.parametrize("q43_id", ["43", "Q43"])
def test_compare_results_separates_pre_and_post_q43_while_keeping_other_queries_comparable(tmp_path: Path, q43_id: str):
    baseline_path = tmp_path / "historical.json"
    current_path = tmp_path / "post_transition.json"
    baseline_path.write_text(
        json.dumps(_clickbench_bundle(query_revisions=None, q1_ms=10.0, q43_ms=100.0, q43_id=q43_id)),
        encoding="utf-8",
    )
    current_path.write_text(
        json.dumps(
            _clickbench_bundle(
                query_revisions={CLICKBENCH_Q43_QUERY_ID: CLICKBENCH_Q43_REVISION_LIMIT_OFFSET},
                q1_ms=10.0,
                q43_ms=2.0,
                q43_id=q43_id,
            )
        ),
        encoding="utf-8",
    )

    exporter = ResultExporter(output_dir=tmp_path, anonymize=False)
    comparison = exporter.compare_results(baseline_path, current_path)

    assert [q["query_id"] for q in comparison["query_comparisons"]] == ["1"]
    assert len(comparison["incomparable_queries"]) == 1
    separated = comparison["incomparable_queries"][0]
    assert separated["query_id"] == q43_id
    assert separated["baseline_revision"] == CLICKBENCH_Q43_REVISION_UNPAGINATED
    assert separated["current_revision"] == CLICKBENCH_Q43_REVISION_LIMIT_OFFSET
    assert separated["baseline_time_ms"] == 100.0
    assert separated["current_time_ms"] == 2.0

    compat = comparison["generation_compatibility"]
    assert compat["status"] == "partial"
    assert compat["compatible"] is True
    assert "Q43" in compat["warning"]
    assert compat["query_workload"]["separated_queries"] == ["Q43"]

    assert comparison["performance_changes"]["total_execution_time"]["change_percent"] == 0.0
    assert comparison["summary"]["total_queries_compared"] == 1
    assert comparison["summary"]["separated_queries"] == 1
    assert _check_regression(comparison, 0.10) is False

    meta = SimpleNamespace(benchmark_name="ClickBench", platform="DuckDB", scale_factor=1.0)
    text_report = _format_text_comparison(comparison, meta, meta, show_all=True)
    md_report = _format_markdown_comparison(comparison, meta, meta, show_all=True)
    html_report = _format_html_comparison(comparison, meta, meta)
    exported_html = Path(exporter.export_comparison_report(comparison, tmp_path / "report.html")).read_text(
        encoding="utf-8"
    )
    for rendered in (text_report, md_report, html_report, exported_html):
        assert CLICKBENCH_Q43_REVISION_UNPAGINATED in rendered
        assert CLICKBENCH_Q43_REVISION_LIMIT_OFFSET in rendered
        assert "Separated Queries" in rendered or "SEPARATED QUERIES" in rendered


@pytest.mark.parametrize("status,ms", [("FAILED", 20), ("SKIPPED", None), ("SUCCESS", None)])
def test_unusable_baseline_is_reported_without_a_false_regression(tmp_path, status, ms):
    baseline, current = tmp_path / "baseline.json", tmp_path / "current.json"
    for path, state, time in ((baseline, status, ms), (current, "SUCCESS", 10)):
        bundle = make_v2_result_dict(queries=[{"id": "1", "ms": time, "rows": 1, "status": state}])
        path.write_text(json.dumps(bundle))
    result = ResultExporter(output_dir=tmp_path, anonymize=False).compare_results(baseline, current)
    assert result["query_comparisons"] == []
    assert result["performance_changes"] == {}
    assert result["summary"]["separated_queries"] == 1
    (excluded,) = result["incomparable_queries"]
    assert excluded["query_id"] == "1"
    assert excluded["baseline_status"] == status
    assert excluded["current_time_ms"] == 10
    assert not _check_regression(result, 0.1)
    meta = SimpleNamespace(benchmark_name="TPC-H", platform="DuckDB", scale_factor=0.01)
    assert excluded["reason"] in _format_text_comparison(result, meta, meta, show_all=False)


@pytest.mark.parametrize("reverse", [False, True])
def test_catalog_expansion_does_not_change_shared_query_totals(tmp_path: Path, reverse: bool):
    paths = [tmp_path / "old.json", tmp_path / "new.json"]
    queries = [{"id": "count_star", "ms": 10, "rows": 1, "status": "SUCCESS"}]
    for path in paths:
        bundle = make_v2_result_dict(
            benchmark_id="read_primitives",
            benchmark_name="Read Primitives",
            queries=queries,
            total_ms=sum(q["ms"] for q in queries),
        )
        path.write_text(json.dumps(bundle))
        queries.append({"id": "optimizer_simplify_singleton", "ms": 1000, "rows": 1, "status": "SUCCESS"})

    if reverse:
        paths.reverse()
    result = ResultExporter(output_dir=tmp_path, anonymize=False).compare_results(*paths)
    for metric in ("total_execution_time", "average_query_time"):
        change = result["performance_changes"][metric]
        assert change["baseline"] == change["current"] == 0.01
    assert result["summary"]["total_queries_compared"] == 1
    assert _check_regression(result, 0.1) is reverse


def test_compare_results_keeps_q43_when_both_runs_share_revision(tmp_path: Path):
    revision = {CLICKBENCH_Q43_QUERY_ID: CLICKBENCH_Q43_REVISION_LIMIT_OFFSET}
    baseline_path = tmp_path / "post_a.json"
    current_path = tmp_path / "post_b.json"
    baseline_path.write_text(json.dumps(_clickbench_bundle(query_revisions=revision, q43_ms=4.0)), encoding="utf-8")
    current_path.write_text(json.dumps(_clickbench_bundle(query_revisions=revision, q43_ms=5.0)), encoding="utf-8")

    comparison = ResultExporter(output_dir=tmp_path, anonymize=False).compare_results(baseline_path, current_path)

    assert [q["query_id"] for q in comparison["query_comparisons"]] == ["1", "43"]
    assert "incomparable_queries" not in comparison
    assert comparison["generation_compatibility"]["status"] == "compatible"
    assert comparison["generation_compatibility"]["warning"] is None


def test_platform_comparison_separates_q43_across_transition_without_invalidating_other_queries(tmp_path: Path):
    old_path = tmp_path / "old.json"
    new_path = tmp_path / "new.json"
    old_path.write_text(
        json.dumps(_clickbench_bundle(query_revisions=None, q1_ms=10.0, q43_ms=50.0, platform="DuckDB")),
        encoding="utf-8",
    )
    new_path.write_text(
        json.dumps(
            _clickbench_bundle(
                query_revisions={CLICKBENCH_Q43_QUERY_ID: CLICKBENCH_Q43_REVISION_LIMIT_OFFSET},
                q1_ms=12.0,
                q43_ms=2.0,
                platform="DataFusion",
            )
        ),
        encoding="utf-8",
    )

    comparison = PlatformComparison.from_files([old_path, new_path])
    validation = comparison.validate()
    assert validation.is_valid is True
    assert validation.common_queries == ["1"]

    report = comparison.compare()
    assert list(report.query_comparisons) == ["1"]
    assert report.metadata["workload_transitions"]
    assert "Q43" in report.metadata["workload_transitions"]
    rankings_by_platform = {ranking.platform: ranking for ranking in report.rankings}
    assert rankings_by_platform["DuckDB"].geometric_mean_time == pytest.approx(10.0)
    assert rankings_by_platform["DuckDB"].total_time == pytest.approx(10.0)
    assert rankings_by_platform["DataFusion"].geometric_mean_time == pytest.approx(12.0)
    assert rankings_by_platform["DataFusion"].total_time == pytest.approx(12.0)
    assert report.winner == "DuckDB"


def test_result_database_separates_q43_revisions_in_rankings_and_trends(tmp_path: Path):
    from datetime import datetime, timedelta, timezone

    from benchbox.core.results.database import RankingConfig, ResultDatabase

    db = ResultDatabase(tmp_path / "results.db")
    now = datetime.now(timezone.utc)
    older_ts = (now - timedelta(days=2)).isoformat()
    newer_ts = (now - timedelta(days=1)).isoformat()

    old_bundle = _clickbench_bundle(
        query_revisions=None, q1_ms=10.0, q43_ms=50.0, platform="DuckDB", timestamp=older_ts
    )
    old_bundle["phases"] = {"power_test": {"status": "COMPLETED", "duration_ms": 60}}
    old_duck = reconstruct_benchmark_results(old_bundle)
    old_duck.execution_id = "cb-old-duck"
    old_duck.timestamp = now - timedelta(days=2)
    old_duck.validation_status = "PASSED"
    old_duck.geometric_mean_execution_time = 0.02236

    new_bundle = _clickbench_bundle(
        query_revisions={CLICKBENCH_Q43_QUERY_ID: CLICKBENCH_Q43_REVISION_LIMIT_OFFSET},
        q1_ms=10.0,
        q43_ms=2.0,
        platform="DuckDB",
        timestamp=newer_ts,
    )
    new_bundle["phases"] = {"power_test": {"status": "COMPLETED", "duration_ms": 12}}
    new_duck = reconstruct_benchmark_results(new_bundle)
    new_duck.execution_id = "cb-new-duck"
    new_duck.timestamp = now - timedelta(days=1)
    new_duck.validation_status = "PASSED"
    new_duck.geometric_mean_execution_time = 0.00447

    db.store_result(old_duck)
    db.store_result(new_duck)

    rankings = db.calculate_rankings("ClickBench", 1.0, RankingConfig(lookback_days=30), include_unofficial=True)
    lanes = {ranking.lane: ranking for ranking in rankings}
    assert len(lanes) == 2
    assert any(lane.endswith("/q43-limit-10-offset-1000") for lane in lanes)
    assert any("/q43-limit-10-offset-1000" not in lane for lane in lanes)
    for ranking in rankings:
        assert ranking.rank == 1
        assert ranking.sample_count == 1

    trends = db.get_performance_trends("DuckDB", "ClickBench", 1.0, periods=2, period_days=30)
    assert len(trends) == 1
    assert trends[0].sample_count == 1
    assert trends[0].avg_geometric_mean_ms == pytest.approx(4.47)


def test_compare_results_handles_missing_and_differently_spelled_q43_on_mixed_revisions(tmp_path: Path):
    base_with_43 = tmp_path / "base_43.json"
    curr_with_q43 = tmp_path / "curr_q43.json"
    curr_without_q43 = tmp_path / "curr_no_q43.json"

    base_payload = _clickbench_bundle(query_revisions=None, q1_ms=10.0, q43_ms=200.0, q43_id="43")
    curr_q43_payload = _clickbench_bundle(
        query_revisions={CLICKBENCH_Q43_QUERY_ID: CLICKBENCH_Q43_REVISION_LIMIT_OFFSET},
        q1_ms=10.0,
        q43_ms=2.0,
        q43_id="Q43",
    )
    curr_no_q43_payload = _clickbench_bundle(
        query_revisions={CLICKBENCH_Q43_QUERY_ID: CLICKBENCH_Q43_REVISION_LIMIT_OFFSET},
        q1_ms=10.0,
        q43_ms=2.0,
        q43_id="43",
    )
    curr_no_q43_payload["queries"] = [q for q in curr_no_q43_payload["queries"] if q["id"] != "43"]

    base_with_43.write_text(json.dumps(base_payload), encoding="utf-8")
    curr_with_q43.write_text(json.dumps(curr_q43_payload), encoding="utf-8")
    curr_without_q43.write_text(json.dumps(curr_no_q43_payload), encoding="utf-8")

    exporter = ResultExporter(output_dir=tmp_path, anonymize=False)

    spelled_diff = exporter.compare_results(base_with_43, curr_with_q43)
    assert [q["query_id"] for q in spelled_diff["query_comparisons"]] == ["1"]
    assert len(spelled_diff["incomparable_queries"]) == 1
    assert spelled_diff["incomparable_queries"][0]["baseline_time_ms"] == 200.0
    assert spelled_diff["incomparable_queries"][0]["current_time_ms"] == 2.0
    assert spelled_diff["performance_changes"]["total_execution_time"]["change_percent"] == 0.0

    missing_one_side = exporter.compare_results(base_with_43, curr_without_q43)
    assert [q["query_id"] for q in missing_one_side["query_comparisons"]] == ["1"]
    assert len(missing_one_side["incomparable_queries"]) == 1
    assert missing_one_side["incomparable_queries"][0]["baseline_time_ms"] == 200.0
    assert missing_one_side["incomparable_queries"][0]["current_time_ms"] is None
    assert missing_one_side["performance_changes"]["total_execution_time"]["change_percent"] == 0.0

    meta = SimpleNamespace(benchmark_name="ClickBench", platform="DuckDB", scale_factor=1.0)
    assert "n/a" in _format_text_comparison(missing_one_side, meta, meta, show_all=True)
    assert "n/a" in _format_markdown_comparison(missing_one_side, meta, meta, show_all=True)
    assert "n/a" in _format_html_comparison(missing_one_side, meta, meta)
    assert "n/a" in Path(exporter.export_comparison_report(missing_one_side, tmp_path / "missing.html")).read_text(
        encoding="utf-8"
    )


def test_platform_comparison_suppresses_whole_run_cost_analysis_across_transition(tmp_path: Path):
    old_bundle = _clickbench_bundle(query_revisions=None, q1_ms=10.0, q43_ms=50.0, platform="Snowflake")
    old_bundle["cost"] = {"total_usd": 1.25, "model": "actual"}
    new_bundle = _clickbench_bundle(
        query_revisions={CLICKBENCH_Q43_QUERY_ID: CLICKBENCH_Q43_REVISION_LIMIT_OFFSET},
        q1_ms=12.0,
        q43_ms=2.0,
        platform="BigQuery",
    )
    new_bundle["cost"] = {"total_usd": 0.90, "model": "actual"}
    old_path = tmp_path / "old_cost.json"
    new_path = tmp_path / "new_cost.json"
    old_path.write_text(json.dumps(old_bundle), encoding="utf-8")
    new_path.write_text(json.dumps(new_bundle), encoding="utf-8")

    comparison = PlatformComparison.from_files([old_path, new_path])
    validation = comparison.validate()
    assert validation.is_valid is True
    report = comparison.compare()
    assert report.cost_analysis is None


def test_file_backed_performance_trends_separates_clickbench_q43_eras(tmp_path: Path):
    from benchbox.core.results.analytics import get_performance_trends

    (tmp_path / "cb_old.json").write_text(
        json.dumps(
            _clickbench_bundle(
                query_revisions=None,
                q1_ms=10.0,
                q43_ms=100.0,
                timestamp="2026-12-01T10:00:00",
            )
        ),
        encoding="utf-8",
    )
    (tmp_path / "cb_new.json").write_text(
        json.dumps(
            _clickbench_bundle(
                query_revisions={CLICKBENCH_Q43_QUERY_ID: CLICKBENCH_Q43_REVISION_LIMIT_OFFSET},
                q1_ms=10.0,
                q43_ms=2.0,
                timestamp="2026-12-03T10:00:00",
            )
        ),
        encoding="utf-8",
    )

    trends = get_performance_trends(tmp_path, platform="DuckDB", benchmark="clickbench", metric="total_time")
    assert trends["status"] == "success"
    assert trends["summary"]["run_count"] == 1
    assert trends["data_points"][0]["file"] == "cb_new.json"
    assert trends["workload_revision"] == f"{CLICKBENCH_Q43_QUERY_ID}={CLICKBENCH_Q43_REVISION_LIMIT_OFFSET}"
    assert trends["excluded_other_workload_runs"] == 1


def test_file_backed_aggregates_keep_clickbench_q43_eras_in_separate_groups(tmp_path: Path):
    from benchbox.core.results.analytics import aggregate_results

    (tmp_path / "cb_old.json").write_text(
        json.dumps(_clickbench_bundle(query_revisions=None, q1_ms=10.0, q43_ms=100.0)), encoding="utf-8"
    )
    (tmp_path / "cb_new.json").write_text(
        json.dumps(
            _clickbench_bundle(
                query_revisions={CLICKBENCH_Q43_QUERY_ID: CLICKBENCH_Q43_REVISION_LIMIT_OFFSET},
                q1_ms=10.0,
                q43_ms=2.0,
            )
        ),
        encoding="utf-8",
    )

    aggregates = aggregate_results(tmp_path, benchmark="clickbench", group_by="platform")["aggregates"]

    assert set(aggregates) == {"DuckDB", "DuckDB/q43-limit-10-offset-1000"}
    assert aggregates["DuckDB"]["run_count"] == 1
    assert aggregates["DuckDB/q43-limit-10-offset-1000"]["run_count"] == 1


def test_detect_regressions_separates_transitioned_q43(tmp_path: Path):
    (tmp_path / "run_old.json").write_text(
        json.dumps(
            _clickbench_bundle(
                query_revisions=None,
                q1_ms=10.0,
                q43_ms=5.0,
                timestamp="2026-12-01T10:00:00",
            )
        ),
        encoding="utf-8",
    )
    (tmp_path / "run_new.json").write_text(
        json.dumps(
            _clickbench_bundle(
                query_revisions={CLICKBENCH_Q43_QUERY_ID: CLICKBENCH_Q43_REVISION_LIMIT_OFFSET},
                q1_ms=10.0,
                q43_ms=50.0,
                timestamp="2026-12-03T10:00:00",
            )
        ),
        encoding="utf-8",
    )

    result = detect_regressions(tmp_path, platform="DuckDB", benchmark="clickbench", threshold_percent=10.0)
    assert result["status"] == "completed"
    assert result["regressions"] == []
    assert result["summary"]["total_queries"] == 1
    assert len(result["separated_queries"]) == 1
    assert result["separated_queries"][0]["baseline_revision"] == CLICKBENCH_Q43_REVISION_UNPAGINATED
    assert result["separated_queries"][0]["current_revision"] == CLICKBENCH_Q43_REVISION_LIMIT_OFFSET


def _unit_price_run(platform: str, mode: str, version: str | None) -> dict:
    revisions = None if version else current_query_revisions("read_primitives", platform=platform, mode=mode)
    return {
        "benchmark": {"id": "read_primitives", "query_revisions": revisions},
        "platform": {"name": platform},
        "config": {"mode": mode},
        "export": {"benchbox_version": version or "0.6.1"},
    }


@pytest.mark.parametrize(
    ("baseline", "current", "separated"),
    [
        (("Polars", "dataframe", "0.6.1"), ("Polars", "dataframe", None), True),
        (("Polars", "dataframe", "0.6.0"), ("Polars", "dataframe", None), False),
        (("Polars", "dataframe", None), ("DataFusion", "sql", None), False),
        (("Pandas", "dataframe", "0.6.1"), ("Pandas", "dataframe", None), False),
        (("DataFusion", "sql", "0.6.1"), ("DataFusion", "sql", None), False),
    ],
    ids=["0.6.1-polars-new", "0.6.0-polars-new", "new-polars-new-sql", "old-pandas-new", "old-sql-new"],
)
def test_only_released_fixed_quotient_results_are_kept_apart(baseline, current, separated) -> None:
    runs = [_unit_price_run(*run) for run in (baseline, current)]
    results = [SimpleNamespace(benchmark_id="read_primitives", _corpus_rule_data=run) for run in runs]
    expected = ["decimal_arithmetic"] if separated else []

    assert list(find_query_revision_transitions(*runs)) == expected
    assert list(find_results_query_revision_transitions(results)) == expected
    assert [bundle_query_workload_tag(run) for run in runs] == [None, None]


@pytest.mark.parametrize(("run_date", "separated"), [("2026-12-20", False), ("2026-12-31", True), ("2027-01-02", True)])
def test_a_result_without_a_version_is_placed_by_its_run_date(run_date: str, separated: bool) -> None:
    unversioned = _unit_price_run("Polars", "dataframe", "0.6.1")
    del unversioned["export"]
    unversioned["run"] = {"timestamp": f"{run_date}T10:00:00"}

    transitions = find_query_revision_transitions(unversioned, _unit_price_run("Polars", "dataframe", None))

    assert list(transitions) == (["decimal_arithmetic"] if separated else [])
