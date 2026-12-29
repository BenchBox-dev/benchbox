from __future__ import annotations

import copy
import json
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from benchbox.core.results.bundle_json_schema import DEFAULT_OUTPUT
from benchbox.core.results.loader import reconstruct_benchmark_results
from benchbox.core.results.query_workload_policy import (
    VECTOR_SEARCH_Q5_REVISION_HNSW,
    VECTOR_SEARCH_Q5_REVISION_PGVECTOR_HNSW,
    VECTOR_SEARCH_Q5_REVISION_UNAVAILABLE,
    bundle_query_workload_tag,
    check_query_workload_compatibility,
    current_query_revisions,
    find_query_revision_transitions,
    find_results_query_revision_transitions,
    stored_query_workload_tag,
)
from benchbox.core.results.schema import SchemaV2ValidationError, SchemaV2Validator, build_result_payload
from benchbox.core.runner.runner import _attach_query_revisions
from tests.fixtures.result_dict_fixtures import make_benchmark_results

pytestmark = [pytest.mark.unit, pytest.mark.fast]

MEASURED = {
    "query_id": "Q5",
    "probe_id": 1,
    "measurements": 10,
    "recall_at_10": 0.9,
    "queries_per_second": 250.0,
    "latency_ms": {"p50": 3.0},
    "recall_probes": 100,
    "min_recall_at_10": 0.3,
    "table_copy_ms": 12.0,
    "index_build_ms": 340.0,
}
COHORT_KEYS = ("recall_probes", "min_recall_at_10", "table_copy_ms", "index_build_ms")
DUCKDB_EVIDENCE = {**MEASURED, "operator": "HNSW_INDEX_SCAN"}
POSTGRESQL_EVIDENCE = {
    **MEASURED,
    "operator": "Index Scan",
    "backend": "postgresql",
    "index_method": "hnsw",
    "extension_version": "0.8.0",
    "index_opclass": "vector_cosine_ops",
}


def _result(platform: str, evidence: dict[str, Any], **extras: Any):
    result = make_benchmark_results(
        benchmark_id="vector_search",
        benchmark_name="Vector Search",
        platform=platform,
        total_queries=1,
        successful_queries=1,
        query_results=[
            {"query_id": "Q5", "status": "SUCCESS", "execution_time_seconds": 0.01, "run_type": "measurement"}
        ],
        vector_search=copy.deepcopy(evidence),
        **extras,
    )
    return _attach_query_revisions(result)


def _payload(platform: str, evidence: dict[str, Any]) -> dict[str, Any]:
    return build_result_payload(_result(platform, evidence))


def test_postgresql_evidence_round_trips_with_its_own_q5_revision() -> None:
    payload = _payload("PostgreSQL", POSTGRESQL_EVIDENCE)
    assert payload["benchmark"]["query_revisions"] == {"Q5": VECTOR_SEARCH_Q5_REVISION_PGVECTOR_HNSW}
    SchemaV2Validator().validate(payload)
    loaded = reconstruct_benchmark_results(json.loads(json.dumps(payload)))
    assert loaded.vector_search == POSTGRESQL_EVIDENCE
    assert loaded.query_revisions == {"Q5": VECTOR_SEARCH_Q5_REVISION_PGVECTOR_HNSW}
    assert build_result_payload(loaded)["benchmark"]["vector_search"] == POSTGRESQL_EVIDENCE


def test_skipped_q5_never_claims_another_platforms_index():
    for platform in ("PostgreSQL", "Polars", "ClickHouse"):
        result = make_benchmark_results(
            benchmark_id="vector_search",
            benchmark_name="Vector Search",
            platform=platform,
            query_results=[{"query_id": "Q5", "status": "SKIPPED"}],
        )
        revisions = _attach_query_revisions(result).query_revisions
        if platform == "PostgreSQL":
            assert revisions == {"Q5": VECTOR_SEARCH_Q5_REVISION_PGVECTOR_HNSW}
        else:
            assert revisions == {"Q5": VECTOR_SEARCH_Q5_REVISION_UNAVAILABLE}
            bundle = build_result_payload(result)
            assert reconstruct_benchmark_results(bundle).query_revisions == revisions
            assert bundle_query_workload_tag(bundle) == "q5-not-supported"
            assert stored_query_workload_tag("vector_search", {"query_revisions": revisions}) == "q5-not-supported"


def _legacy_payload() -> dict[str, Any]:
    payload = _payload("DuckDB", DUCKDB_EVIDENCE)
    payload["version"] = payload["result_schema_version"] = "2.14"
    evidence = payload["benchmark"]["vector_search"]
    for key in COHORT_KEYS:
        del evidence[key]
    evidence["latency_ms"] = {"p50": 3.0, "p95": 4.0, "p99": 5.0}
    return payload


def test_single_probe_2_14_evidence_still_loads_and_versions_do_not_mix() -> None:
    validator = Draft202012Validator(json.loads(DEFAULT_OUTPUT.read_text(encoding="utf-8")))
    legacy = _legacy_payload()
    SchemaV2Validator().validate(legacy)
    assert validator.is_valid(legacy)
    assert reconstruct_benchmark_results(copy.deepcopy(legacy)).vector_search == legacy["benchmark"]["vector_search"]

    relabelled = _legacy_payload()
    relabelled["version"] = relabelled["result_schema_version"] = "2.15"
    backdated = _payload("DuckDB", DUCKDB_EVIDENCE)
    backdated["version"] = backdated["result_schema_version"] = "2.14"
    for payload in (relabelled, backdated):
        assert not validator.is_valid(payload)
        with pytest.raises(SchemaV2ValidationError):
            SchemaV2Validator().validate(payload)


def test_duckdb_legacy_evidence_and_revision_are_unchanged() -> None:
    assert current_query_revisions("vector_search") == {"Q5": VECTOR_SEARCH_Q5_REVISION_HNSW}
    payload = _payload("DuckDB", DUCKDB_EVIDENCE)
    assert payload["benchmark"]["query_revisions"] == {"Q5": VECTOR_SEARCH_Q5_REVISION_HNSW}
    assert payload["benchmark"]["vector_search"] == DUCKDB_EVIDENCE
    SchemaV2Validator().validate(payload)
    assert reconstruct_benchmark_results(json.loads(json.dumps(payload))).vector_search == DUCKDB_EVIDENCE


def _drop(key: str):
    return lambda payload: payload["benchmark"]["vector_search"].pop(key)


def _set(key: str, value: Any):
    return lambda payload: payload["benchmark"]["vector_search"].__setitem__(key, value)


MALFORMED = {
    "duckdb-operator-with-backend": _set("operator", "HNSW_INDEX_SCAN"),
    "operator-wrong": _set("operator", "Seq Scan"),
    "method": _set("index_method", "ivfflat"),
    "opclass": _set("index_opclass", "vector_l2_ops"),
    "backend": _set("backend", "duckdb"),
    "empty-extension": _set("extension_version", " "),
    "numeric-extension": _set("extension_version", 8),
    "missing-probe-count": _drop("recall_probes"),
    "single-probe": _set("recall_probes", 1),
    "partial-cohort": _set("recall_probes", 99),
    "negative-build": _set("index_build_ms", -1),
    "missing-extension": _drop("extension_version"),
    "extra-key": _set("operator_note", "x"),
    "platform": lambda payload: payload["platform"].__setitem__("name", "DuckDB"),
    "unrecorded-revision": lambda payload: payload["benchmark"].pop("query_revisions"),
    "duckdb-revision": lambda payload: payload["benchmark"]["query_revisions"].__setitem__(
        "Q5", VECTOR_SEARCH_Q5_REVISION_HNSW
    ),
}


@pytest.mark.parametrize("mutate", MALFORMED.values(), ids=MALFORMED)
def test_postgresql_evidence_must_be_an_exact_consistent_pair(mutate) -> None:
    payload = _payload("PostgreSQL", POSTGRESQL_EVIDENCE)
    mutate(payload)
    with pytest.raises(SchemaV2ValidationError):
        SchemaV2Validator().validate(payload)
    with pytest.raises(Exception, match="vector_search"):
        reconstruct_benchmark_results(json.loads(json.dumps(payload)))
    assert not Draft202012Validator(json.loads(DEFAULT_OUTPUT.read_text(encoding="utf-8"))).is_valid(payload)


@pytest.mark.parametrize(
    "mutate",
    [_set("min_recall_at_10", 0.95), _set("latency_ms", {"p50": 3.0, "p99": 5.0})],
    ids=["minimum-above-mean", "p99-from-ten-samples"],
)
def test_impossible_or_undersampled_statistics_are_refused(mutate) -> None:
    payload = _payload("DuckDB", DUCKDB_EVIDENCE)
    mutate(payload)
    with pytest.raises(SchemaV2ValidationError, match="invalid HNSW evidence"):
        SchemaV2Validator().validate(payload)


@pytest.mark.parametrize(
    ("platform", "revision", "operator"),
    [
        ("Trino", "duckdb-hnsw", "HNSW_INDEX_SCAN"),
        ("MotherDuck", "duckdb-hnsw", "HNSW_INDEX_SCAN"),
        ("PostgreSQL", "duckdb-hnsw", "HNSW_INDEX_SCAN"),
        ("DuckDB", "duckdb-hnsw", "Index Scan"),
        ("DuckDB", "postgresql-pgvector-hnsw", "HNSW_INDEX_SCAN"),
        ("DuckDB", "exact-scan", "HNSW_INDEX_SCAN"),
        ("DuckDB", "duckdb-hnsw-banana", "HNSW_INDEX_SCAN"),
        ("DuckDB", None, "HNSW_INDEX_SCAN"),
    ],
)
def test_duckdb_evidence_requires_matching_platform_revision_and_scan(platform, revision, operator):
    payload = _payload("DuckDB", DUCKDB_EVIDENCE)
    payload["platform"]["name"] = platform
    payload["benchmark"]["query_revisions"]["Q5"] = revision
    payload["benchmark"]["vector_search"]["operator"] = operator
    with pytest.raises(SchemaV2ValidationError, match="vector_search"):
        SchemaV2Validator().validate(payload)
    with pytest.raises(ValueError, match="vector_search"):
        reconstruct_benchmark_results(payload)
    assert not Draft202012Validator(json.loads(DEFAULT_OUTPUT.read_text(encoding="utf-8"))).is_valid(payload)


@pytest.mark.parametrize("version", ["2.13", "2.16"])
def test_unversioned_duckdb_probe_from_legacy_and_direct_runs_loads(version):
    payload = _legacy_payload() if version == "2.13" else _payload("DuckDB", DUCKDB_EVIDENCE)
    payload["version"] = payload["result_schema_version"] = version
    del payload["benchmark"]["query_revisions"]
    SchemaV2Validator().validate(payload)
    assert Draft202012Validator(json.loads(DEFAULT_OUTPUT.read_text(encoding="utf-8"))).is_valid(payload)
    assert reconstruct_benchmark_results(payload).vector_search == payload["benchmark"]["vector_search"]


def test_pgvector_cannot_be_backdated_to_duckdb_only_schema() -> None:
    payload = _payload("PostgreSQL", POSTGRESQL_EVIDENCE)
    payload["version"] = payload["result_schema_version"] = "2.14"
    with pytest.raises(SchemaV2ValidationError, match="2.15"):
        SchemaV2Validator().validate(payload)
    with pytest.raises(ValueError, match="2.15"):
        reconstruct_benchmark_results(payload)
    assert not Draft202012Validator(json.loads(DEFAULT_OUTPUT.read_text(encoding="utf-8"))).is_valid(payload)


def test_json_schema_accepts_both_engines() -> None:
    validator = Draft202012Validator(json.loads(DEFAULT_OUTPUT.read_text(encoding="utf-8")))
    assert validator.is_valid(_payload("PostgreSQL", POSTGRESQL_EVIDENCE))
    assert validator.is_valid(_payload("DuckDB", DUCKDB_EVIDENCE))


def test_engines_are_separated_in_comparison_and_ranking_cohorts() -> None:
    duckdb, postgresql = _payload("DuckDB", DUCKDB_EVIDENCE), _payload("PostgreSQL", POSTGRESQL_EVIDENCE)
    transitions = find_results_query_revision_transitions(
        [_result("DuckDB", DUCKDB_EVIDENCE), _result("PostgreSQL", POSTGRESQL_EVIDENCE)]
    )
    assert transitions["Q5"]["revisions"] == [VECTOR_SEARCH_Q5_REVISION_HNSW, VECTOR_SEARCH_Q5_REVISION_PGVECTOR_HNSW]
    assert "different ANN engines" in transitions["Q5"]["reason"]
    pairwise = check_query_workload_compatibility(duckdb, postgresql)
    assert pairwise["separated_queries"] == ["Q5"]
    assert bundle_query_workload_tag(duckdb) != bundle_query_workload_tag(postgresql)
    assert stored_query_workload_tag(
        "vector_search", {"query_revisions": postgresql["benchmark"]["query_revisions"]}
    ) == ("q5-postgresql-pgvector-hnsw")
    assert check_query_workload_compatibility(postgresql, copy.deepcopy(postgresql))["status"] == "compatible"


TUNED = {"platform_optimizations": {"hnsw_settings": {"ef_search": 512, "m": 32}}}
OTHER = {"platform_optimizations": {"hnsw_settings": {"ef_search": 64, "m": 32}}}


@pytest.mark.parametrize(
    ("platform", "evidence", "base"),
    [
        ("DuckDB", DUCKDB_EVIDENCE, VECTOR_SEARCH_Q5_REVISION_HNSW),
        ("PostgreSQL", POSTGRESQL_EVIDENCE, VECTOR_SEARCH_Q5_REVISION_PGVECTOR_HNSW),
    ],
)
def test_hnsw_settings_survive_the_round_trip_and_never_share_a_cohort(platform, evidence, base) -> None:
    validator = Draft202012Validator(json.loads(DEFAULT_OUTPUT.read_text(encoding="utf-8")))
    untuned = _payload(platform, evidence)
    assert untuned["benchmark"]["query_revisions"] == {"Q5": base}
    tuned, other = (
        build_result_payload(_result(platform, evidence, tunings_applied=tunings)) for tunings in (TUNED, OTHER)
    )
    assert tuned["benchmark"]["query_revisions"] == {"Q5": f"{base}-ef_search-512-m-32"}
    for payload in (tuned, other):
        SchemaV2Validator().validate(payload)
        assert validator.is_valid(payload)
        loaded = reconstruct_benchmark_results(json.loads(json.dumps(payload)))
        assert loaded.query_revisions == payload["benchmark"]["query_revisions"]
        assert loaded.vector_search == evidence
    assert len({bundle_query_workload_tag(payload) for payload in (untuned, tuned, other)}) == 3
    for current in (untuned, other):
        compared = check_query_workload_compatibility(tuned, current)
        assert compared["separated_queries"] == ["Q5"]
        assert "different HNSW settings" in find_query_revision_transitions(tuned, current)["Q5"]["reason"]
    assert check_query_workload_compatibility(tuned, copy.deepcopy(tuned))["status"] == "compatible"


@pytest.mark.parametrize(
    ("version", "suffix"),
    [("2.15", "-ef_search-512"), ("2.16", "-ef_search-0"), ("2.16", "-m-32-ef_search-512"), ("2.16", "-tuned")],
)
@pytest.mark.parametrize(("platform", "evidence"), [("DuckDB", DUCKDB_EVIDENCE), ("PostgreSQL", POSTGRESQL_EVIDENCE)])
def test_hnsw_settings_need_schema_2_16_and_the_canonical_form(version, suffix, platform, evidence) -> None:
    payload = _payload(platform, evidence)
    payload["version"] = payload["result_schema_version"] = version
    payload["benchmark"]["query_revisions"]["Q5"] += suffix
    with pytest.raises(SchemaV2ValidationError, match="vector_search"):
        SchemaV2Validator().validate(payload)
    with pytest.raises(ValueError, match="vector_search"):
        reconstruct_benchmark_results(payload)
    assert not Draft202012Validator(json.loads(DEFAULT_OUTPUT.read_text(encoding="utf-8"))).is_valid(payload)


def test_stored_2_15_evidence_stays_valid() -> None:
    validator = Draft202012Validator(json.loads(DEFAULT_OUTPUT.read_text(encoding="utf-8")))
    for platform, evidence in (("DuckDB", DUCKDB_EVIDENCE), ("PostgreSQL", POSTGRESQL_EVIDENCE)):
        payload = _payload(platform, evidence)
        payload["version"] = payload["result_schema_version"] = "2.15"
        SchemaV2Validator().validate(payload)
        assert validator.is_valid(payload)


def test_the_run_summary_shows_recall_with_a_tuned_q5_latency() -> None:
    from benchbox.core.visualization.post_run_summary import generate_post_run_summary

    result = _result("DuckDB", DUCKDB_EVIDENCE, tunings_applied=TUNED)
    result.query_results[0]["execution_time_ms"] = 10.0
    chart = generate_post_run_summary(result, color=False).query_histogram
    assert "Q5 recall@10: 90.0% over 100 probes (duckdb-hnsw-ef_search-512-m-32)" in chart


@pytest.mark.parametrize("output_format", ["text", "markdown", "html", "json"])
def test_compare_shows_recall_with_tuned_q5_latency(output_format, tmp_path) -> None:
    from click.testing import CliRunner

    from benchbox.cli.app import cli

    slower = {**DUCKDB_EVIDENCE, "recall_at_10": 0.4}
    paths = []
    for name, evidence in (("b.json", slower), ("c.json", DUCKDB_EVIDENCE)):
        path = tmp_path / name
        path.write_text(json.dumps(build_result_payload(_result("DuckDB", evidence, tunings_applied=TUNED))))
        paths.append(str(path))
    report = tmp_path / "report"
    result = CliRunner().invoke(cli, ["compare", *paths, "--format", output_format, "--output", str(report)])
    assert result.exit_code == 0, result.output
    text = report.read_text(encoding="utf-8")
    revision = "duckdb-hnsw-ef_search-512-m-32"
    if output_format == "json":
        assert json.loads(text)["vector_recall"] == {
            "baseline": f"40.0% over 100 probes ({revision})",
            "current": f"90.0% over 100 probes ({revision})",
        }
    else:
        assert (
            f"Q5 recall@10: baseline 40.0% over 100 probes ({revision}); current 90.0% over 100 probes ({revision})"
        ) in text
        assert "not comparable" not in text


@pytest.mark.parametrize("older_schema", ["2.13", "2.14"])
@pytest.mark.parametrize("newer_schema", ["2.15", "2.16"])
@pytest.mark.parametrize("output_format", ["text", "markdown", "html", "json"])
def test_compare_marks_recall_from_different_probe_counts(older_schema, newer_schema, output_format, tmp_path) -> None:
    from click.testing import CliRunner

    from benchbox.cli.app import cli

    paths = []
    for version, evidence in (
        (older_schema, {**DUCKDB_EVIDENCE, "recall_at_10": 0.4}),
        (newer_schema, DUCKDB_EVIDENCE),
    ):
        payload = build_result_payload(_result("DuckDB", evidence))
        payload.update({key: version for key in ("version", "result_schema_version") if key in payload})
        if version == older_schema:
            for key in COHORT_KEYS:
                del payload["benchmark"]["vector_search"][key]
            payload["benchmark"]["vector_search"]["latency_ms"] = {"p50": 3.0, "p95": 4.0, "p99": 5.0}
        path = tmp_path / f"{version}.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        paths.append(str(path))
    report = tmp_path / "report"
    result = CliRunner().invoke(cli, ["compare", *paths, "--format", output_format, "--output", str(report)])

    assert result.exit_code == 0, result.output
    text = report.read_text(encoding="utf-8")
    assert "40.0% over 1 probe (duckdb-hnsw)" in text
    assert "90.0% over 100 probes (duckdb-hnsw)" in text
    assert "not comparable: recall was measured on different numbers of probes" in text
