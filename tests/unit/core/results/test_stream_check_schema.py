from __future__ import annotations

import copy
import json

import pytest
from jsonschema import Draft202012Validator

from benchbox.core.expected_results.row_count_references import QUERY_IDS
from benchbox.core.results.builder import BenchmarkInfoInput, ResultBuilder
from benchbox.core.results.bundle_json_schema import DEFAULT_OUTPUT
from benchbox.core.results.exporter import ResultExporter
from benchbox.core.results.loader import reconstruct_benchmark_results
from benchbox.core.results.models import ExecutionPhases, PowerTestPhase, SetupPhase, ValidationPhase
from benchbox.core.results.platform_info import PlatformInfoInput
from benchbox.core.results.query_execution import QueryExecutionContractError, normalize_row_count_validation
from benchbox.core.results.query_normalizer import normalize_query_result
from benchbox.core.results.schema import SchemaV2ValidationError, SchemaV2Validator, build_result_payload
from benchbox.core.validation import stream_checks as checks_module
from benchbox.validation.bundle import (
    ValidationResult,
    _validate_row_count_validation,
    _validate_stream_checks_section,
    validate_bundles,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _evidence(check: str, status: str = "PASSED", **extra) -> dict:
    return {
        "status": status,
        "expected": 5 if check in ("exact", "invariant") else None,
        "actual": 5,
        "check": check,
        "bound": "exactly 5" if check in ("exact", "invariant") else "at least 1 row",
        "seed": 1001,
        "streams_index": None,
        **extra,
    }


def _row(query_id: str, evidence: dict) -> dict:
    return {
        "query_id": query_id,
        "status": "SUCCESS",
        "run_type": "measurement",
        "iteration": 1,
        "execution_time_seconds": 0.25,
        "rows_returned": 5,
        "row_count_validation": evidence,
    }


def _payload() -> dict:
    builder = ResultBuilder(
        benchmark=BenchmarkInfoInput(name="TPC-DS", scale_factor=1.0),
        platform=PlatformInfoInput(name="duckdb", platform_version="1.3.2"),
    )
    builder.add_query_results(
        [
            normalize_query_result(_row("2", _evidence("exact"))),
            normalize_query_result(_row("93", _evidence("never_empty"))),
            normalize_query_result(
                _row(
                    "1",
                    _evidence(
                        "structural", "SKIPPED", warning="parameter sensitive: x", expected=None, bound="at most 100"
                    ),
                )
            ),
        ]
    )
    return build_result_payload(builder.build())


@pytest.fixture(autouse=True)
def _clear_references():
    checks_module.clear_reference_cache()
    yield
    checks_module.clear_reference_cache()


def test_the_writer_records_the_validation_object_and_the_row_evidence_fields() -> None:
    payload = _payload()

    assert payload["version"] == payload["result_schema_version"] == "2.12"
    stream_checks = payload["validation"]["stream_checks"]
    assert stream_checks["checks"] == {"exact": 1, "never_empty": 1, "structural": 1}
    reference = stream_checks["references"][0]
    assert reference["file"] == "tpcds_row_counts_sf1.json" and reference["sample_draws"] >= 512
    evidence = payload["queries"][0]["row_count_validation"]
    assert evidence["check"] == "exact" and evidence["bound"] == "exactly 5" and evidence["seed"] == 1001
    SchemaV2Validator().validate(payload)
    Draft202012Validator(json.loads(DEFAULT_OUTPUT.read_text(encoding="utf-8"))).validate(payload)


def test_a_pass_by_must_return_rows_stays_passed_in_the_written_row() -> None:
    evidence = _payload()["queries"][1]["row_count_validation"]

    assert evidence["status"] == "PASSED" and evidence["check"] == "never_empty" and evidence["expected"] is None


def test_the_stream_check_fields_are_refused_below_schema_2_7() -> None:
    payload = copy.deepcopy(_payload())
    payload["version"] = payload["result_schema_version"] = "2.6"

    with pytest.raises(SchemaV2ValidationError, match="2.7"):
        SchemaV2Validator().validate(payload)
    without_object = {key: value for key, value in payload.items() if key != "validation"}
    with pytest.raises(SchemaV2ValidationError, match="2.7"):
        SchemaV2Validator().validate(without_object)


def test_the_json_schema_refuses_the_fields_below_2_7() -> None:
    payload = copy.deepcopy(_payload())
    payload["version"] = payload["result_schema_version"] = "2.6"
    validator = Draft202012Validator(json.loads(DEFAULT_OUTPUT.read_text(encoding="utf-8")))

    assert list(validator.iter_errors(payload))


@pytest.mark.parametrize(
    "mutate",
    [
        lambda e: e.update(check="unknown"),
        lambda e: e.pop("bound"),
        lambda e: e.update(bound=""),
        lambda e: e.update(seed=-1),
        lambda e: e.update(streams_index=True),
    ],
)
def test_malformed_stream_check_evidence_is_refused_by_the_writer_and_the_validator(mutate) -> None:
    evidence = _evidence("exact")
    mutate(evidence)

    with pytest.raises(QueryExecutionContractError):
        normalize_row_count_validation(evidence, rows_returned=5)
    result = ValidationResult("test")
    _validate_row_count_validation(0, {"rows": 5, "row_count_validation": evidence}, "2.7", result)
    assert result.errors


@pytest.mark.parametrize(
    ("check", "bound", "actual", "valid"),
    [
        ("never_empty", "at least 1 row", None, False),
        ("never_empty", "at least 1 row", 0, False),
        ("never_empty", "at least 1 row", 1, True),
        ("range", "2 to 5", None, False),
        ("range", "2 to 5", 1, False),
        ("range", "2 to 5", 2, True),
        ("range", "2 to 5", 5, True),
        ("range", "2 to 5", 6, False),
        ("range", "5 to 2", 3, False),
        ("range", "2-5", 3, False),
    ],
)
def test_passed_stream_check_evidence_must_match_its_bound(check, bound, actual, valid) -> None:
    evidence = _evidence(check, bound=bound, actual=actual)
    result = ValidationResult("test")
    _validate_row_count_validation(0, {"rows": actual, "row_count_validation": evidence}, "2.7", result)
    if valid:
        assert not result.errors
        assert normalize_row_count_validation(evidence, rows_returned=actual) == evidence
    else:
        assert result.errors
        with pytest.raises(QueryExecutionContractError, match="must satisfy the bound"):
            normalize_row_count_validation(evidence, rows_returned=actual)


def test_a_structural_check_alone_cannot_pass_a_row() -> None:
    evidence = _evidence("structural", "PASSED", expected=None, bound="at most 100")

    with pytest.raises(QueryExecutionContractError):
        normalize_row_count_validation(evidence, rows_returned=5)


def test_the_bundle_validator_accepts_the_object_and_rejects_a_malformed_one() -> None:
    payload = _payload()
    accepted = ValidationResult("test")
    _validate_stream_checks_section(payload, "2.7", accepted)
    assert not accepted.errors

    broken = copy.deepcopy(payload)
    broken["validation"]["stream_checks"]["references"][0]["sha256"] = "nope"
    rejected = ValidationResult("test")
    _validate_stream_checks_section(broken, "2.7", rejected)
    assert rejected.errors
    early = ValidationResult("test")
    _validate_stream_checks_section(payload, "2.6", early)
    assert early.errors


def _exported_obt_bundle(tmp_path):
    reference = checks_module.reference_for("tpcds_obt", 1.0)
    assert reference is not None
    stream = reference.exact_stream(1001, None)
    assert stream is not None
    builder = ResultBuilder(
        benchmark=BenchmarkInfoInput(name="tpcds_obt", scale_factor=1.0),
        platform=PlatformInfoInput(name="DuckDB", platform_version="1.3.2", execution_mode="sql"),
    )
    builder.add_table_stats("tpcds_sales_returns_obt", 1_000_000)
    validation = ValidationPhase(
        duration_ms=5, row_count_validation="PASSED", schema_validation="PASSED", data_integrity_checks="PASSED"
    )
    builder.add_execution_metadata("requested_iterations", 1)
    builder.add_execution_metadata("run_config", {"seed": stream.seed, "phases": ["power"]})
    power = PowerTestPhase(
        start_time="",
        end_time="",
        duration_ms=23_250,
        query_executions=[],
        geometric_mean_time=0.25,
        power_at_size=0.0,
        query_count=len(stream.row_counts),
        success=True,
    )
    builder.set_execution_phases(ExecutionPhases(setup=SetupPhase(validation=validation), power_test=power))
    builder.set_total_duration(30.0)
    native_version = reference.provenance["generator"]["query_generation"]["native_generator_version"]
    builder.set_query_generator_source(
        lambda: {"backend": "native", "name": "benchbox-datagen", "version": native_version, "wrapped_queries": []}
    )
    for query_id in QUERY_IDS["tpcds_obt"]:
        count = stream.row_counts[query_id]
        row = _row(
            query_id,
            _evidence(
                "exact",
                actual=count,
                expected=count,
                bound=f"exactly {count}",
                seed=stream.seed,
                streams_index=stream.streams_index,
            ),
        )
        builder.add_query_result(normalize_query_result({**row, "rows_returned": count, "test_type": "power"}))
    result = builder.build()
    result.data_generation_hash = reference.provenance["generator"]["data_stamp"]["data_generation_identity_hash"]

    path = ResultExporter(output_dir=tmp_path).export_result(result)["json"]
    payload = json.loads(path.read_text(encoding="utf-8"))
    return path, payload, result, stream


def test_obt_stream_receipt_survives_export_and_is_required_at_admission(tmp_path) -> None:
    path, payload, result, stream = _exported_obt_bundle(tmp_path)
    Draft202012Validator(json.loads(DEFAULT_OUTPUT.read_text(encoding="utf-8"))).validate(payload)
    assert not (errors := validate_bundles([path])[0].errors), errors

    receipt = payload["validation"]["stream_checks"]["references"][0]
    assert receipt["data_stamp"] == payload["benchmark"]["data_generation_hash"]
    from benchbox.core.results.database import ResultDatabase

    db = ResultDatabase(tmp_path / "ranking.db")
    unsigned = copy.deepcopy(payload)
    del unsigned["validation"]["stream_checks"]
    unsigned["queries"][0]["ms"] = 999
    unsigned["summary"]["validation"] = "failed"
    db.store_result(reconstruct_benchmark_results(unsigned), data=unsigned)
    previous = db.get_result(result.execution_id)
    assert db.get_queries(previous.id)[0].execution_time_ms == 999
    assert not db.calculate_rankings(result.benchmark_name, 1.0)
    assert db.import_results_from_directory(tmp_path, pattern=path.name)[0] == 1
    stored = db.get_result(result.execution_id)
    workload = stored.metadata["obt_workload"]
    assert "seed-1001" in workload.split("+")
    assert f"qgen-{payload['validation']['stream_checks']['references'][0]['query_generation_hash'][:12]}" in workload
    assert f"layout-{payload['benchmark']['data_generation_hash'][:12]}" in workload
    assert stored.geometric_mean_ms == pytest.approx(250)
    assert stored.id == previous.id
    assert stored.validation_status == "PASSED"
    assert [row.execution_time_ms for row in db.get_queries(stored.id)] == [250] * len(stream.row_counts)
    assert {(q.phase, q.run_number, q.iteration) for q in db.get_queries(stored.id)} == {("power", 1, 1)}
    assert db.import_results_from_directory(tmp_path, pattern=path.name)[:2] == (0, 1)
    assert db.calculate_rankings(result.benchmark_name, 1.0)
    broken = copy.deepcopy(payload)
    broken["queries"][0]["rows"] += 1
    path.write_text(json.dumps(broken), encoding="utf-8")
    assert db.import_results_from_directory(tmp_path, pattern=path.name)[:2] == (0, 1)
    assert not db.calculate_rankings(result.benchmark_name, 1.0)
    assert db.get_result(result.execution_id).validation_status == "FAILED"
    assert not db.get_queries(stored.id)
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert db.import_results_from_directory(tmp_path, pattern=path.name)[0] == 1
    assert db.calculate_rankings(result.benchmark_name, 1.0)
    replacement = copy.deepcopy(payload)
    replacement["run"]["id"] = "replacement-run"
    path.write_text(json.dumps(replacement), encoding="utf-8")
    assert db.import_results_from_directory(tmp_path, pattern=path.name)[0] == 1
    assert db.get_result(result.execution_id).validation_status == "FAILED"
    assert not db.get_queries(stored.id)
    assert db.get_result("replacement-run").validation_status == "PASSED"
    withdrawn = copy.deepcopy(payload)
    withdrawn["summary"]["validation"] = "no_reference"
    withdrawn["queries"][0]["ms"] = 125
    path.write_text(json.dumps(withdrawn), encoding="utf-8")
    db.import_results_from_directory(tmp_path, pattern=path.name)
    assert not db.calculate_rankings(result.benchmark_name, 1.0)
    assert db.get_queries(stored.id)[0].execution_time_ms == 125
    assert db.get_result(result.execution_id).geometric_mean_ms is None
    stale = tmp_path / "stale.json"
    stale.write_text(json.dumps(payload), encoding="utf-8")
    assert db.import_results_from_directory(tmp_path, pattern=stale.name)[:2] == (0, 1)
    assert not db.calculate_rankings(result.benchmark_name, 1.0)
    withdrawn["queries"][0]["ms"] = 111
    stale.write_text(json.dumps(withdrawn), encoding="utf-8")
    assert db.import_results_from_directory(tmp_path, pattern=stale.name) == (0, 0, 1)
    assert db.get_queries(stored.id)[0].execution_time_ms == 125
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert db.import_results_from_directory(tmp_path, pattern=path.name)[0] == 1
    assert db.calculate_rankings(result.benchmark_name, 1.0)
    failed = copy.deepcopy(payload)
    failed["queries"][0]["status"] = "FAILED"
    del failed["queries"][0]["ms"]
    failed["summary"]["validation"] = "failed"
    path.write_text(json.dumps(failed), encoding="utf-8")
    assert db.import_results_from_directory(tmp_path, pattern=path.name)[0] == 1
    assert not db.calculate_rankings(result.benchmark_name, 1.0)
    assert db.get_result(result.execution_id).geometric_mean_ms is None

    from benchbox.core.results.comparison_modes import bundle_mode_differences, results_mode_differences

    other = copy.deepcopy(payload)
    other["config"]["seed"] = 1002
    assert any("OBT workload" in diff for diff in bundle_mode_differences(payload, other))
    reconstructed = [reconstruct_benchmark_results(candidate) for candidate in (payload, other)]
    assert any("OBT workload" in diff for diff in results_mode_differences(reconstructed))
    payload["phases"]["power_test"]["status"] = "completed"
    republished = build_result_payload(reconstruct_benchmark_results(payload))
    assert republished["phases"]["power_test"]["status"] == "COMPLETED"
    assert republished["run"]["iterations"] == 1
    assert republished["config"]["seed"] == stream.seed
    assert republished["config"]["phases"] == ["power"]
    path.write_text(json.dumps(republished), encoding="utf-8")
    assert not (errors := validate_bundles([path])[0].errors), errors

    def admission_errors(mutated_payload: dict) -> list[str]:
        path.write_text(json.dumps(mutated_payload), encoding="utf-8")
        return validate_bundles([path])[0].errors

    requested = copy.deepcopy(payload)
    requested["benchmark"]["mode"] = "combined"
    assert any("completed phases.throughput_test" in error for error in admission_errors(requested))
    rebuilt = build_result_payload(reconstruct_benchmark_results(requested))
    assert any("completed phases.throughput_test" in error for error in admission_errors(rebuilt))
    from benchbox.cli.commands.publish import _redacted_publish_source

    assert _redacted_publish_source(path) == (None, None)
    for field in ("test_type", "iter"):
        incomplete = copy.deepcopy(payload)
        del incomplete["queries"][0][field]
        assert admission_errors(incomplete)
    other = copy.deepcopy(payload)
    other["phases"]["power_test_2"] = other["phases"]["power_test"]
    assert any("OBT workload" in diff for diff in bundle_mode_differences(payload, other))
    requested = copy.deepcopy(payload)
    requested.setdefault("execution", {})["phases"] = ["throughput"]
    assert any("completed phases.throughput_test" in error for error in admission_errors(requested))

    for missing_part in ("14a", "14b", "23a", "23b", "24a", "24b"):
        broken = copy.deepcopy(payload)
        row = next(row for row in broken["queries"] if row["id"] == missing_part)
        row["run_type"] = "warmup"
        broken["queries"].append({**row, "id": missing_part[:-1], "run_type": "measurement"})
        assert any(
            f"covers 92 of 93 catalog statements (missing: {missing_part})" in error
            for error in admission_errors(broken)
        )

    broken = copy.deepcopy(payload)
    broken["validation"]["stream_checks"]["references"][0]["data_stamp"] = "0" * 64
    assert any("receipt must match the shipped row-count reference" in error for error in admission_errors(broken))

    broken["validation"]["stream_checks"]["references"].clear()
    assert any("receipt must match the shipped row-count reference" in error for error in admission_errors(broken))

    wrong_gen = copy.deepcopy(payload)
    wrong_gen["config"]["query_generator"]["version"] = "0.4.0"
    assert any("config.query_generator must match" in error for error in admission_errors(wrong_gen))

    wrong_totals = copy.deepcopy(payload)
    wrong_totals["validation"]["stream_checks"]["checks"]["exact"] = 92
    assert any("does not match bundle query rows" in error for error in admission_errors(wrong_totals))


def test_obt_malformed_reimport_withdraws_the_ranked_result(tmp_path) -> None:
    from benchbox.core.results.database import ResultDatabase

    path, payload, result, _ = _exported_obt_bundle(tmp_path)
    db = ResultDatabase(tmp_path / "ranking.db")
    assert db.import_results_from_directory(tmp_path, pattern=path.name)[0] == 1
    assert db.calculate_rankings(result.benchmark_name, 1.0)
    malformed = copy.deepcopy(payload)
    del malformed["queries"][0]["status"]
    path.write_text(json.dumps(malformed), encoding="utf-8")
    db.import_results_from_directory(tmp_path, pattern=path.name)
    assert not db.calculate_rankings(result.benchmark_name, 1.0)
    assert db.get_result(result.execution_id).validation_status == "FAILED"
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert db.import_results_from_directory(tmp_path, pattern=path.name)[0] == 1
    assert db.calculate_rankings(result.benchmark_name, 1.0)
    for corruption in ({"id": None}, {"id": {"nested": 1}}, {"stream": [1]}):
        malformed = copy.deepcopy(payload)
        malformed["queries"][0].update(corruption)
        path.write_text(json.dumps(malformed), encoding="utf-8")
        db.import_results_from_directory(tmp_path, pattern=path.name)
        assert not db.calculate_rankings(result.benchmark_name, 1.0), corruption
        assert db.get_result(result.execution_id).validation_status == "FAILED"
        path.write_text(json.dumps(payload), encoding="utf-8")
        assert db.import_results_from_directory(tmp_path, pattern=path.name)[0] == 1


def test_obt_retargeted_import_path_withdraws_the_previous_run(tmp_path) -> None:
    from benchbox.core.results.database import ResultDatabase

    path, payload, result, _ = _exported_obt_bundle(tmp_path)
    link = tmp_path / "latest.json"
    link.symlink_to(path)
    db = ResultDatabase(tmp_path / "ranking.db")
    assert db.import_results_from_directory(tmp_path, pattern=link.name)[0] == 1
    second = copy.deepcopy(payload)
    second["run"]["id"] = "second-run"
    target = tmp_path / "run-b.json.txt"
    target.write_text(json.dumps(second), encoding="utf-8")
    link.unlink()
    link.symlink_to(target)
    db.import_results_from_directory(tmp_path, pattern=link.name)
    assert db.get_result(result.execution_id).validation_status == "FAILED"
    invalid = tmp_path / "invalid.json.txt"
    invalid.write_text("{", encoding="utf-8")
    link.unlink()
    link.symlink_to(invalid)
    db.import_results_from_directory(tmp_path, pattern=link.name)
    assert db.get_result("second-run").validation_status == "FAILED"


def test_obt_rejects_phase_shorter_than_its_measurements(tmp_path) -> None:
    path, payload, _, _ = _exported_obt_bundle(tmp_path)
    payload["phases"]["power_test"]["duration_ms"] = 1
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert any("shorter than" in error for error in validate_bundles([path])[0].errors)


def test_obt_workload_key_follows_the_query_generation_and_layout(tmp_path) -> None:
    from benchbox.core.results.query_workload_policy import bundle_query_workload_tag

    _, payload, _, _ = _exported_obt_bundle(tmp_path)
    regenerated = copy.deepcopy(payload)
    regenerated["validation"]["stream_checks"]["references"][0]["query_generation_hash"] = "1" * 64
    relaid = copy.deepcopy(payload)
    relaid["benchmark"]["data_generation_hash"] = "2" * 64
    tags = {bundle_query_workload_tag(candidate) for candidate in (payload, regenerated, relaid)}
    assert len(tags) == 3


def test_obt_publish_dry_run_applies_the_evidence_check(tmp_path) -> None:
    from click.testing import CliRunner

    from benchbox.cli.commands.publish import publish

    path, payload, _, _ = _exported_obt_bundle(tmp_path)
    del payload["validation"]["stream_checks"]
    path.write_text(json.dumps(payload), encoding="utf-8")
    result = CliRunner().invoke(
        publish, ["run", str(path), "--dry-run", "--label", "community-submission", "--target", str(tmp_path / "out")]
    )
    assert result.exit_code != 0
    assert "would publish" not in result.output
    assert "stream" in result.output.lower()
