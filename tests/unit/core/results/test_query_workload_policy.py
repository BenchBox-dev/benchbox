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
    current_query_revisions,
    effective_query_revisions,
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
    assert "LIMIT 10 OFFSET 1000" in separated["reason"]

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
    assert any("43" in warning and "workload transition" in warning for warning in validation.warnings)

    report = comparison.compare()
    assert list(report.query_comparisons) == ["1"]
    assert "Q43" in report.metadata["workload_transitions"]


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
