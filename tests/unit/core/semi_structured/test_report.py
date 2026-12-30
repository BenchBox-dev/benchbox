from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from benchbox.core.results.loader import reconstruct_benchmark_results
from benchbox.core.results.models import BenchmarkResults
from benchbox.core.results.result_digest import LEGACY_RESULT_DIGEST_VERSION, compute_result_digest
from benchbox.core.results.schema import build_result_payload
from benchbox.core.semi_structured.report import build_comparison_report, fixed_mix_seconds

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _export(scale: float = 1.0, **metadata: Any) -> dict[str, Any]:
    query_ids = [f"SS{i:02d}" for i in range(1, 21)]
    queries = [
        {
            "query_id": query_id,
            "status": "SUCCESS",
            "execution_time_ms": 1000 * rank * factor * scale,
            "rows_returned": 1,
            "iteration": iteration,
        }
        for rank, query_id in enumerate(query_ids, 1)
        for iteration, factor in enumerate((100, 1, 2, 9))
    ]
    payload = build_result_payload(
        BenchmarkResults(
            benchmark_name="Semi Structured",
            platform="duckdb",
            platform_info={"version": "1.5.0"},
            scale_factor=1.0,
            execution_id="report-test",
            timestamp=datetime(2026, 8, 5, tzinfo=UTC),
            duration_seconds=99999,
            total_queries=len(queries),
            successful_queries=len(queries),
            failed_queries=0,
            query_results=queries,
        )
    )
    payload["benchmark"]["semi_structured"] = {
        "profile": "events",
        "seed": 42,
        "row_count": 100,
        "logical_sha256": "a" * 64,
        "sha256": ["b" * 64],
        "table_mode": "external",
        "layout": "unshredded",
        "validated_queries": query_ids,
        "threads": 1,
        "cache_policy": "warm",
        "codec": "zstd",
        "row_group_size": 10_000,
        "clustered": False,
        "drift": 0.1,
        "setup_seconds": 10.0,
        "storage_bytes": 1000,
        "promoted_paths": [[]],
        **metadata,
    }
    return payload


def test_evidence_survives_reload_and_re_export() -> None:
    exported = _export()

    re_exported = build_result_payload(reconstruct_benchmark_results(exported))

    evidence = dict(re_exported["benchmark"]["semi_structured"])
    assert evidence.pop("fixed_mix_seconds") == fixed_mix_seconds(exported)
    assert evidence == exported["benchmark"]["semi_structured"]
    assert build_comparison_report(re_exported, re_exported)["changed_axis"] == "repeat"


def test_comparison_rejects_mixed_result_digest_versions() -> None:
    baseline, candidate = _export(), _export()
    rows = [(1,)]
    baseline["queries"][1]["digest"] = compute_result_digest(rows, version=LEGACY_RESULT_DIGEST_VERSION)
    candidate["queries"][1]["digest"] = compute_result_digest(rows)

    with pytest.raises(ValueError, match="Mismatched query measurement identities or result evidence"):
        build_comparison_report(baseline, candidate)


def test_fixed_mix_uses_each_query_median_and_excludes_warmup_and_setup() -> None:
    baseline = _export()
    baseline["queries"].reverse()
    candidate = _export(0.5, layout="deep", sha256=["c" * 64], storage_bytes=600, promoted_paths=[["bucket"]])
    assert fixed_mix_seconds(baseline) == 420
    report = build_comparison_report(baseline, candidate)
    assert report["fixed_mix"] == {
        "baseline_seconds": 420,
        "candidate_seconds": 210,
        "baseline_over_candidate": 2,
    }
    assert report["per_query"]["SS01"]["baseline_seconds"] == 2
    assert report["storage_efficiency"]["candidate_over_baseline"] == pytest.approx(0.6)
    assert report["projection_reconstruction"]["reconstruction"]["candidate_seconds"] == 17
    assert report["type_drift"]["candidate_seconds"] == 15
    assert report["flexibility"]["presence"]["candidate_seconds"] == 16
    assert report["flexibility"]["dynamic_keys"]["candidate_seconds"] == 18
    assert report["optimizer"]["flat_over_materialized"]["candidate"] == pytest.approx(19 / 20)
    assert report["shredding"]["mirror_over_bucket"]["candidate"] == pytest.approx(10 / 9)
    assert report["shredding"]["candidate_source_promoted_paths"] == [["bucket"]]


@pytest.mark.parametrize("reverse", [False, True])
def test_native_ingest_payback_keeps_unlike_storage_sizes_separate(reverse: bool) -> None:
    external = _export()
    native = _export(0.5, table_mode="native", setup_seconds=221, storage_bytes=2000)
    report = build_comparison_report(native, external) if reverse else build_comparison_report(external, native)
    payback = report["native_ingest_break_even"]
    assert payback["payback_side"] == ("baseline" if reverse else "candidate")
    assert payback["additional_setup_seconds"] == 211
    assert payback["savings_seconds_per_mix"] == 210
    assert payback["payback_mixes"] == 2
    assert report["per_query"]["SS01"]["native_ingest_break_even"]["payback_executions"] == 211
    assert report["per_query"]["SS20"]["native_ingest_break_even"]["payback_executions"] == 11
    assert report["storage_efficiency"]["candidate_over_baseline"] is None


@pytest.mark.parametrize(
    ("scale", "setup", "status", "mixes"),
    [
        (1.0, 12.0, "no_sustained_payback", None),
        (2.0, 1.0, "no_sustained_payback", None),
        (1.0, 10.0, "no_extra_setup", 0),
        (0.5, None, "missing_setup", None),
    ],
)
def test_payback_never_invents_savings_or_setup(
    scale: float, setup: float | None, status: str, mixes: int | None
) -> None:
    report = build_comparison_report(_export(), _export(scale, table_mode="native", setup_seconds=setup))
    assert report["native_ingest_break_even"]["status"] == status
    assert report["native_ingest_break_even"]["payback_mixes"] == mixes


def test_cross_engine_requires_identical_external_layout_and_files() -> None:
    baseline = _export()
    candidate = _export()
    candidate["platform"] = {"name": "datafusion", "version": "52.0"}
    assert build_comparison_report(baseline, candidate)["changed_axis"] == "platform"
    candidate["benchmark"]["semi_structured"]["sha256"] = ["c" * 64]
    with pytest.raises(ValueError, match="identical files"):
        build_comparison_report(baseline, candidate)


@pytest.mark.parametrize("change", [{"codec": "snappy"}, {"row_group_size": 20_000}, {"clustered": True}])
def test_accepts_controlled_physical_changes(change: dict[str, Any]) -> None:
    report = build_comparison_report(_export(), _export(sha256=["c" * 64], **change))
    assert report["changed_axis"] == next(iter(change))


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"codec": "snappy", "clustered": True}, "more than one axis"),
        ({"table_mode": "native", "sha256": ["c" * 64]}, "file hashes"),
        ({"row_count": 101}, "row_count"),
        ({"logical_sha256": "f" * 64}, "logical_sha256"),
        ({"layout": "unsupported"}, "unsupported layout"),
        ({"cache_policy": "cold"}, "cache_policy"),
        ({"validated_queries": ["SS01"]}, "validated_queries"),
    ],
)
def test_rejects_mismatched_or_invalid_workload(change: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        build_comparison_report(_export(), _export(**change))


@pytest.mark.parametrize("problem", ["absent", "duplicate", "skipped", "zero", "infinite", "unsupported"])
def test_score_unavailable_with_incomplete_or_invalid_measurements(problem: str) -> None:
    candidate = _export()
    queries = candidate["queries"]
    if problem == "absent":
        candidate["queries"] = [q for q in queries if q["id"] != "SS20"]
    elif problem == "duplicate":
        queries.append(dict(queries[-1]))
    elif problem == "skipped":
        queries[-1]["status"] = "SKIPPED"
    elif problem == "zero":
        queries[-1]["ms"] = 0
    elif problem == "infinite":
        queries[-1]["ms"] = float("inf")
    elif problem == "unsupported":
        queries[-1]["id"] = "SS22"
    assert fixed_mix_seconds(candidate) is None
    with pytest.raises(ValueError):
        build_comparison_report(_export(), candidate)


def test_rejects_unequal_measured_iterations_or_results() -> None:
    candidate = _export()
    candidate["queries"][-1]["rows"] = 2
    with pytest.raises(ValueError, match="result evidence"):
        build_comparison_report(_export(), candidate)
    candidate["queries"].pop()
    with pytest.raises(ValueError, match="measurement identities"):
        build_comparison_report(_export(), candidate)


def _subset(*ids: str, **kwargs: Any) -> dict[str, Any]:
    payload = _export(validated_queries=list(ids), **kwargs)
    payload["queries"] = [query for query in payload["queries"] if query["id"] in ids]
    return payload


def test_cross_engine_struct_subset_has_per_query_ratios_without_fixed_mix() -> None:
    baseline = _subset("SS01", "SS02", "SS03", layout="struct")
    candidate = _subset("SS01", "SS02", "SS03", layout="struct", scale=0.5)
    candidate["platform"] = {"name": "datafusion", "version": "52.0"}
    report = build_comparison_report(baseline, candidate)
    assert report["changed_axis"] == "platform"
    assert report["fixed_mix"] is None
    assert fixed_mix_seconds(candidate) is None
    assert set(report["per_query"]) == {"SS01", "SS02", "SS03"}
    assert report["per_query"]["SS03"]["baseline_over_candidate"] == 2
    assert report["optimizer"]["flat_over_materialized"] is None


def test_partial_comparison_cannot_estimate_ingest_payback() -> None:
    baseline = _subset("SS01")
    native = _subset("SS01", table_mode="native", scale=0.5)
    report = build_comparison_report(baseline, native)
    assert report["native_ingest_break_even"]["status"] == "missing_fixed_mix"
    assert report["native_ingest_break_even"]["payback_mixes"] is None
    with pytest.raises(ValueError, match="measurement identities"):
        build_comparison_report(baseline, _subset("SS02"))
    native["queries"].append(dict(native["queries"][-1]))
    with pytest.raises(ValueError, match="Duplicate measurement"):
        build_comparison_report(baseline, native)


@pytest.mark.parametrize("field", ["fetch_mode", "timing_method"])
def test_partial_comparison_rejects_mismatched_run_controls(field: str) -> None:
    left, right = _subset("SS01"), _subset("SS01")
    if field == "fetch_mode":
        left["run"][field], right["run"][field] = "all", "none"
    else:
        right["run"][field] = left["run"][field] + 1
    with pytest.raises(ValueError, match=rf"run\.{field}"):
        build_comparison_report(left, right)


def test_optional_ss21_never_contributes_to_fixed_mix() -> None:
    baseline, candidate = _export(), _export(0.5)
    for payload in (baseline, candidate):
        payload["benchmark"]["semi_structured"]["validated_queries"].append("SS21")
        payload["queries"].append(dict(payload["queries"][-1], id="SS21", ms=100_000))
    report = build_comparison_report(baseline, candidate)
    assert report["per_query"]["SS21"]["baseline_seconds"] == 100
    assert report["fixed_mix"]["baseline_seconds"] == 420
    assert report["fixed_mix"]["candidate_seconds"] == 210
    candidate["queries"][-1]["status"] = "SKIPPED"
    assert fixed_mix_seconds(candidate) == 210
