from __future__ import annotations

import copy
import json

import pytest

from benchbox.core.dataframe.query_validation import validate_dataframe_query_results
from benchbox.core.expected_results import row_count_references as references
from benchbox.core.expected_results.registry import LoadOutcome, get_registry
from benchbox.core.validation.query_validation import QueryValidator
from benchbox.core.validation.stream_checks import REFERENCE_CHECK_KINDS, QueryGeneration, query_generation_context

pytestmark = [pytest.mark.unit, pytest.mark.fast]

ALL_REFERENCES = [
    (benchmark, scale)
    for benchmark in references.REFERENCE_BENCHMARKS
    for scale in references.reference_scales(benchmark)
]


@pytest.fixture(autouse=True)
def _fresh_registry():
    get_registry().clear_cache()
    yield
    get_registry().clear_cache()


def _payload(benchmark: str = "ssb", scale: float = 0.01) -> dict:
    path = references.reference_path(benchmark, scale)
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("benchmark_id", references.REFERENCE_BENCHMARKS)
def test_every_benchmark_has_references_at_the_ranked_standard_scales(benchmark_id: str) -> None:
    required = {0.01, 0.1, 1.0} if benchmark_id == "tpcds_obt" else {0.01, 0.1, 1.0, 10.0}
    assert required <= set(references.reference_scales(benchmark_id))


@pytest.mark.parametrize(("benchmark_id", "scale"), ALL_REFERENCES)
def test_every_reference_lists_every_query_on_every_stream_with_provenance(benchmark_id: str, scale: float) -> None:
    reference = references.load_row_count_reference(benchmark_id, scale)

    assert reference.kind == references.KIND_ENGINE_AGREEMENT
    assert reference.streams
    for stream in reference.streams.values():
        assert set(stream.row_counts) == set(references.QUERY_IDS[benchmark_id])
    provenance = reference.provenance
    assert set(provenance["engines"]) == {"duckdb", "datafusion"}
    assert len(provenance["data_checksum"]["sha256"]) == 64
    assert provenance["agreement"]["result"] == "identical"
    assert provenance["agreement"]["streams"] == sorted(reference.streams)
    assert provenance["generator"]["data_generator"]
    assert provenance["generated_on"]


@pytest.mark.parametrize("scale", [1.0, 10.0])
def test_tpc_streams_cover_the_minimum_stream_counts(scale: float) -> None:
    assert set(references.load_row_count_reference("tpch", scale).streams) >= {0, 1, 2}
    assert set(references.load_row_count_reference("tpcds", scale).streams) >= {0, 1, 2, 3}


@pytest.mark.parametrize(
    "mutate",
    [
        lambda p: p.update(schema_version=1),
        lambda p: p.update(reference_kind="unlabelled"),
        lambda p: p["provenance"].pop("data_checksum"),
        lambda p: p["provenance"]["engines"].pop("datafusion"),
        lambda p: p["provenance"]["agreement"].update(result="disagree"),
        lambda p: p["streams"]["0"]["row_counts"].pop("1.1"),
        lambda p: p["streams"]["0"]["row_counts"].update({"1.1": -1}),
        lambda p: p["streams"].clear(),
    ],
)
def test_malformed_references_are_rejected(mutate) -> None:
    payload = copy.deepcopy(_payload("ssb", 0.01))
    mutate(payload)

    with pytest.raises(ValueError):
        references.validate_payload(payload, "ssb_row_counts_sf0.01.json")


def test_a_missing_reference_is_reported_not_invented() -> None:
    assert references.has_reference("tpch", 0.5) is False
    with pytest.raises(FileNotFoundError):
        references.load_row_count_reference("tpch", 0.5)


def test_registry_serves_stream_zero_and_labels_the_kind() -> None:
    registry = get_registry()
    reference = references.load_row_count_reference("tpch", 0.01)

    expected, outcome = registry.get_expected_result_detailed("tpch", "4", 0.01, 0)
    assert outcome is LoadOutcome.HIT
    assert expected.expected_row_count == reference.streams[0].row_counts["4"]
    assert expected.reference_kind == references.KIND_ENGINE_AGREEMENT
    assert expected.reference_label.startswith("agreement with duckdb")


def test_sql_reference_neither_certifies_nor_invalidates_obt_dataframe_queries() -> None:
    validator = QueryValidator()
    result = validator.validate_query_result("tpcds_obt", "obt_row_count", 1, scale_factor=1.0)
    assert result.is_valid and result.expected_row_count is None
    assert "DataFrame" in result.warning_message
    assert not validator.validate_query_result("tpcds_obt", "obt_unknown", 1, scale_factor=1.0).is_valid


def test_obt_counts_are_bound_to_their_own_layout_and_parameters() -> None:
    from benchbox.core.validation.stream_checks import run_data_stamp_context, run_query_backend_context
    from benchbox.utils.datagen_backend import BoundDatagenBackend

    scale = 0.01
    reference = references.load_row_count_reference("tpcds_obt", scale)
    stamp = reference.provenance["generator"]["data_stamp"]["data_generation_identity_hash"]
    native_version = reference.provenance["generator"]["query_generation"]["native_generator_version"]
    assert reference.data_stamp == stamp
    assert reference.inapplicable_reason(None, reference.query_generation_hash)
    assert reference.inapplicable_reason(stamp, "different-generator")
    validator = QueryValidator()
    with run_data_stamp_context(stamp):
        missing_backend = validator.validate_query_result("tpcds_obt", "14a", 0, scale_factor=scale)
        assert missing_backend.warning_message and missing_backend.warning_message.startswith("reference data differs")
        with (
            run_query_backend_context(BoundDatagenBackend("native", native_version)),
            pytest.MonkeyPatch.context() as patch,
        ):
            patch.setattr(
                "benchbox.core.validation.stream_checks.unverified_native_query_generator",
                lambda: "installed output contract differs",
            )
            wrong_contract = validator.validate_query_result("tpcds_obt", "14a", 0, scale_factor=scale)
        assert wrong_contract.warning_message and wrong_contract.warning_message.startswith("reference data differs")
        with run_query_backend_context(BoundDatagenBackend("native", native_version)):
            stream = reference.streams[0]
            with query_generation_context(QueryGeneration(seed=stream.seed)):
                query_id, count = next(iter(stream.row_counts.items()))
                passed = validator.validate_query_result("tpcds_obt", query_id, count, scale_factor=scale)
                failed = validator.validate_query_result("tpcds_obt", query_id, count + 1, scale_factor=scale)
                assert passed.is_valid and passed.check == "exact" and passed.expected_row_count == count
                assert not failed.is_valid
            integrity = reference.integrity
            invariant_id, invariant_count = next(iter(integrity.invariant_counts.items()))
            never_empty_id = next(iter(integrity.never_empty))
            with query_generation_context(QueryGeneration(seed=7)):
                matching = validator.validate_query_result(
                    "tpcds_obt", invariant_id, invariant_count, scale_factor=scale
                )
                assert matching.is_valid and matching.check not in REFERENCE_CHECK_KINDS
                wrong = validator.validate_query_result(
                    "tpcds_obt", invariant_id, invariant_count + 1, scale_factor=scale
                )
                assert not wrong.is_valid and wrong.check == "invariant"
                empty = validator.validate_query_result("tpcds_obt", never_empty_id, 0, scale_factor=scale)
                assert not empty.is_valid
    with (
        run_data_stamp_context("0" * 64),
        run_query_backend_context(BoundDatagenBackend("native", native_version)),
    ):
        skipped = validator.validate_query_result("tpcds_obt", "14a", 0, scale_factor=scale)
    assert skipped.warning_message.startswith("reference data differs")


def test_tpch_scale_one_stream_zero_is_the_tpc_answer_set() -> None:
    expected, outcome = get_registry().get_expected_result_detailed("tpch", "4", 1.0, 0)

    assert outcome is LoadOutcome.HIT
    assert expected.reference_kind == references.KIND_TPC_ANSWER_SET


def test_validator_names_the_reference_kind_on_a_pass_and_on_a_failure() -> None:
    validator = QueryValidator()
    count = references.load_row_count_reference("ssb", 0.01).streams[0].row_counts["2.1"]

    passed = validator.validate_query_result("ssb", "2.1", count, scale_factor=0.01)
    failed = validator.validate_query_result("ssb", "2.1", count + 1, scale_factor=0.01)

    assert passed.is_valid and passed.reference_kind == references.KIND_ENGINE_AGREEMENT
    assert not failed.is_valid
    assert failed.reference_kind == references.KIND_ENGINE_AGREEMENT
    assert "Reference: agreement with duckdb" in failed.error_message


def test_validator_checks_a_tpcds_row_against_the_counts_of_its_own_generator_seed() -> None:
    reference = references.load_row_count_reference("tpcds", 0.01)
    differing = next(
        query_id
        for query_id, count in reference.streams[0].row_counts.items()
        if reference.streams[1].row_counts[query_id] != count and query_id not in reference.integrity.invariant_counts
    )
    validator = QueryValidator()

    with query_generation_context(QueryGeneration(seed=1002)):
        wrong = validator.validate_query_result(
            "tpcds", differing, reference.streams[0].row_counts[differing], scale_factor=0.01
        )
        right = validator.validate_query_result(
            "tpcds", differing, reference.streams[1].row_counts[differing], scale_factor=0.01
        )

    assert not wrong.is_valid and wrong.check == "exact"
    assert wrong.expected_row_count == reference.streams[1].row_counts[differing]
    assert right.is_valid and right.seed == 1002


def test_obt_receipt_ignores_only_regeneration_dates(tmp_path, monkeypatch) -> None:
    payload = _payload("tpcds_obt", 1.0)
    original = references.load_row_count_reference("tpcds_obt", 1.0)
    payload["provenance"]["generated_on"] = "2030-01-01"
    payload["integrity"]["sample"]["generated_on"] = "2030-01-02"
    _write_reference(tmp_path, monkeypatch, payload)
    regenerated = references.load_row_count_reference("tpcds_obt", 1.0)
    assert regenerated.file_sha256 != original.file_sha256
    assert regenerated.receipt_sha256 == original.receipt_sha256
    payload["provenance"]["generator"]["description"] = "another generator"
    _write_reference(tmp_path, monkeypatch, payload)
    assert references.load_row_count_reference("tpcds_obt", 1.0).receipt_sha256 != original.receipt_sha256


def _restamp(payload: dict, mutate) -> None:
    mutate(payload["provenance"]["generator"]["data_stamp"])
    if "integrity" in payload:
        mutate(payload["integrity"]["sample"]["data_stamp"])


def _write_reference(tmp_path, monkeypatch, payload: dict) -> None:
    monkeypatch.setattr(references, "REFERENCE_DIR", tmp_path)
    references.reference_path(payload["benchmark"], payload["scale_factor"]).write_text(
        json.dumps(payload), encoding="utf-8"
    )


@pytest.mark.parametrize("benchmark_id", references.REFERENCE_BENCHMARKS)
def test_loader_refuses_a_reference_without_provenance(benchmark_id: str, tmp_path, monkeypatch) -> None:
    payload = copy.deepcopy(_payload(benchmark_id, 0.01))
    del payload["provenance"]
    _write_reference(tmp_path, monkeypatch, payload)

    with pytest.raises(ValueError, match="provenance"):
        references.load_row_count_reference(benchmark_id, 0.01)


@pytest.mark.parametrize("benchmark_id", references.REFERENCE_BENCHMARKS)
@pytest.mark.parametrize("field", ["data_generation_version", "base_constants_hash"])
def test_loader_refuses_a_reference_with_a_stale_data_stamp(
    benchmark_id: str, field: str, tmp_path, monkeypatch
) -> None:
    payload = copy.deepcopy(_payload(benchmark_id, 0.01))
    _restamp(payload, lambda stamp: stamp.update({field: "stale" if field.endswith("hash") else 0}))
    _write_reference(tmp_path, monkeypatch, payload)

    with pytest.raises(ValueError, match="data stamp"):
        references.load_row_count_reference(benchmark_id, 0.01)


def test_loader_refuses_a_reference_with_no_data_stamp(tmp_path, monkeypatch) -> None:
    payload = copy.deepcopy(_payload("tpch", 0.01))
    del payload["provenance"]["generator"]["data_stamp"]
    _write_reference(tmp_path, monkeypatch, payload)

    with pytest.raises(ValueError, match="data stamp"):
        references.load_row_count_reference("tpch", 0.01)


@pytest.mark.parametrize(("benchmark_id", "scale"), ALL_REFERENCES)
def test_no_reference_carries_a_parameter_sensitivity_list(benchmark_id: str, scale: float) -> None:
    assert "parameter_sensitive_query_ids" not in _payload(benchmark_id, scale)
    assert not hasattr(references.load_row_count_reference(benchmark_id, scale), "parameter_sensitive_query_ids")


def test_scale_ten_ssb_reference_records_fixed_query_agreement() -> None:
    reference = references.load_row_count_reference("ssb", 10.0)
    assert reference.integrity is None
    assert set(reference.streams) == {0}
    assert len(reference.streams[0].row_counts) == 13
    agreement = reference.provenance["agreement"]
    assert agreement["result"] == "identical"
    assert set(agreement["engines"]) == {"duckdb", "datafusion"}
    assert agreement["queries_per_stream"] == 13


@pytest.mark.parametrize("benchmark_id", ["tpch", "tpcds"])
def test_scale_ten_integrity_records_draws_and_agreement(benchmark_id: str) -> None:
    reference = references.load_row_count_reference(benchmark_id, 10.0)
    sample = reference.integrity.sample
    assert reference.integrity.draws >= 256
    assert sample["agreement"]["result"] == "identical"
    assert sample["agreement"]["draws"] >= references.MIN_AGREEMENT_DRAWS
    assert set(sample["engines"]) == {"duckdb", "datafusion"}
    assert sample["data_stamp"] == reference.provenance["generator"]["data_stamp"]
    if benchmark_id == "tpcds":
        assert {group["path"] for group in sample["groups"]} == {"per_template", "streams"}


@pytest.mark.parametrize("benchmark_id", ["tpch", "tpcds"])
def test_scale_ten_validators_check_every_recorded_seed(benchmark_id: str) -> None:
    reference = references.load_row_count_reference(benchmark_id, 10.0)
    validator = QueryValidator()
    for stream in reference.streams.values():
        generation = QueryGeneration(seed=stream.seed, streams_index=stream.streams_index)
        measurements = [
            {
                "query_id": query_id,
                "status": "SUCCESS",
                "run_type": "measurement",
                "generation": generation,
                "rows_returned": count,
            }
            for query_id, count in stream.row_counts.items()
        ]
        with query_generation_context(generation):
            for query_id, count in stream.row_counts.items():
                passed = validator.validate_query_result(benchmark_id, query_id, count, scale_factor=10.0)
                failed = validator.validate_query_result(benchmark_id, query_id, count + 1, scale_factor=10.0)
                assert passed.is_valid and passed.expected_row_count == count
                assert passed.reference_kind == references.KIND_ENGINE_AGREEMENT
                assert not failed.is_valid
        summary = validate_dataframe_query_results(measurements, benchmark_name=benchmark_id, scale_factor=10.0)
        assert summary.status == "PASSED"
        assert summary.details["checked"] == len(measurements)
        assert summary.details["reference_kinds"][references.KIND_ENGINE_AGREEMENT]["rows"] == len(measurements)
        assert all(row["row_count_validation"]["status"] == "PASSED" for row in measurements)
        wrong = dict(measurements[0])
        wrong["rows_returned"] += 1
        failing = validate_dataframe_query_results([wrong], benchmark_name=benchmark_id, scale_factor=10.0)
        assert failing.status == "FAILED"
        assert wrong["row_count_validation"]["status"] == "FAILED"
