from __future__ import annotations

import json

import pytest

from benchbox.core.expected_results import row_count_references as references
from benchbox.core.expected_results.models import row_count_validation_record
from benchbox.core.expected_results.query_generation import current_query_generation_stamp
from benchbox.core.results.query_execution import normalize_row_count_validation
from benchbox.core.results.query_status import (
    NO_REFERENCE_VALIDATION_STATUS,
    NOT_VALIDATED_VALIDATION_STATUS,
    PASSED_VALIDATION_STATUS,
    row_count_skip_is_documented,
    row_evidence_roll_up,
)
from benchbox.core.validation import stream_checks
from benchbox.core.validation.stream_checks import QueryGeneration, decide_row_count
from benchbox.utils.datagen_version import compute_base_constants_hash, current_datagen_stamp

pytestmark = [pytest.mark.unit, pytest.mark.fast]

TPCDS_COUNTS = {"1": 100, "2": 2500, "3": 7, "93": 100}
THROUGHPUT_STREAM_COUNT = 9


def _row_counts(benchmark: str, overrides: dict[str, int]) -> dict[str, int]:
    return {query_id: overrides.get(query_id, 5) for query_id in references.QUERY_IDS[benchmark]}


def _groups(benchmark: str) -> list[dict]:
    if benchmark == "tpcds":
        return [
            {"group": "reference", "path": "per_template", "seeds": [1001, 1002, 1003, 1004]},
            {"group": "seedless", "path": "streams", "seeds": [42], "streams": 9},
            {"group": "spread", "path": "per_template", "seeds": list(range(2000, 2188))},
            {"group": "spread", "path": "streams", "seeds": list(range(3000, 3064)), "streams": 4},
            {"group": "load_end_time", "path": "streams", "seeds": list(range(4000, 4008)), "streams": 8},
        ]
    return [
        {"group": "seedless", "path": "qgen", "seeds": [None]},
        {"group": "reference", "path": "qgen", "seeds": list(range(1, 11))},
        {"group": "spread", "path": "qgen", "seeds": list(range(100, 600))},
        {"group": "load_end_time", "path": "qgen", "seeds": list(range(7000, 7010))},
    ]


def _payload(benchmark: str, scale: float, *, invariants: dict[str, int], never_empty: list[str]) -> dict:
    stamp = current_datagen_stamp(benchmark)
    generator = {
        "data_generator": "test",
        "query_generator": "test",
        "data_stamp": stamp,
        "query_generation": current_query_generation_stamp(benchmark),
    }
    checksum = {"algorithm": "test", "sha256": "ab" * 32, "tables": {}}
    streams = {
        "0": {
            "query_parameters": "reference stream",
            "seed": 1001 if benchmark == "tpcds" else None,
            "streams_index": None,
            "row_counts": _row_counts(benchmark, TPCDS_COUNTS if benchmark == "tpcds" else {}),
        }
    }
    if benchmark == "tpcds":
        streams["1"] = {
            "query_parameters": "power stream 1",
            "seed": 1002,
            "streams_index": None,
            "row_counts": _row_counts(benchmark, {"3": 7, "18": 1}),
        }
        streams["5"] = {
            "query_parameters": "throughput stream 1",
            "seed": 42,
            "streams_index": 1,
            "row_counts": _row_counts(benchmark, {"3": THROUGHPUT_STREAM_COUNT}),
        }
    draws = sum(len(g["seeds"]) * g.get("streams", 1) for g in _groups(benchmark))
    engines = {"duckdb": "2.0.0", "datafusion": "55.0.0"}
    return {
        "schema_version": references.SCHEMA_VERSION,
        "benchmark": benchmark,
        "scale_factor": scale,
        "reference_kind": references.KIND_ENGINE_AGREEMENT,
        "streams": streams,
        "provenance": {
            "generator": generator,
            "data_checksum": checksum,
            "engines": engines,
            "generated_on": "2026-11-25",
            "agreement": {"result": "identical", "engines": list(engines), "streams": sorted(int(k) for k in streams)},
            "regenerate": "test",
        },
        "integrity": {
            "sample": {
                "groups": _groups(benchmark),
                "draws": draws,
                "engines": engines,
                "agreement": {"result": "identical", "engines": list(engines), "draws": 64, "statements": 1},
                "data_stamp": stamp,
                "query_generation": generator["query_generation"],
                "data_checksum": checksum["sha256"],
                "benchbox_version": "test",
                "generated_on": "2026-11-25",
                "regenerate": "test",
            },
            "invariant_counts": invariants,
            "never_empty": never_empty,
        },
    }


@pytest.fixture
def reference_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(references, "REFERENCE_DIR", tmp_path)
    for benchmark, scale in (("tpcds", 1.0), ("tpch", 1.0), ("tpch", 0.01)):
        invariants = {"1": 100, "93": 100, "3": 7} if benchmark == "tpcds" else {"1": 4, "5": 5}
        never_empty = ["1", "2", "3", "93"] if benchmark == "tpcds" else ["1", "5", "11", "13", "16", "18"]
        payload = _payload(benchmark, scale, invariants=invariants, never_empty=never_empty)
        (tmp_path / f"{benchmark}_row_counts_sf{scale:g}.json").write_text(json.dumps(payload), encoding="utf-8")
    stream_checks.clear_reference_cache()
    yield tmp_path
    stream_checks.clear_reference_cache()


def _decide(benchmark: str, query: str, rows: int, scale: float = 1.0, **kwargs):
    return decide_row_count(benchmark, query, rows, scale, **kwargs)


def test_exact_reference_is_keyed_by_seed_and_streams_index(reference_dir) -> None:
    ok = _decide("tpcds", "2", 2500, generation=QueryGeneration(seed=1001))
    bad = _decide("tpcds", "2", 2499, generation=QueryGeneration(seed=1001))

    assert ok.is_valid and ok.check == "exact" and ok.bound == "exactly 2500" and ok.seed == 1001
    assert not bad.is_valid and bad.check == "exact"
    assert "tpcds query 2" in bad.error_message and "exactly 2500" in bad.error_message


def test_an_empty_rollup_answer_is_a_documented_skip_only_for_query_18_on_an_engine_that_omits_the_row(
    reference_dir,
) -> None:
    generation = QueryGeneration(seed=1002)
    with stream_checks.run_engine_context("clickhouse-local"):
        empty = _decide("tpcds", "18", 0, generation=generation)
        other_rows = _decide("tpcds", "18", 2, generation=generation)
        detail_reference = _decide("tpcds", "18", 0, generation=QueryGeneration(seed=1001))
        not_q18 = _decide("tpcds", "3", 0, generation=generation)
    with stream_checks.run_engine_context("starrocks"):
        starrocks = _decide("tpcds", "18", 0, generation=generation)
    with stream_checks.run_engine_context("spark"):
        spark = _decide("tpcds", "18", 0, generation=generation)
    with stream_checks.run_engine_context("pyspark-df"):
        dataframe_spark = _decide("tpcds", "18", 0, generation=generation)
    with stream_checks.run_engine_context("duckdb"):
        other_engine = _decide("tpcds", "18", 0, generation=generation)
    other_engine_unset = _decide("tpcds", "18", 0, generation=generation)

    assert spark.is_valid and not dataframe_spark.is_valid
    assert starrocks.is_valid and starrocks.warning_message.startswith("empty rollup:")
    assert empty.is_valid and row_count_skip_is_documented({"warning": empty.warning_message})
    assert empty.warning_message.startswith("empty rollup:")
    assert not any(r.is_valid for r in (other_rows, detail_reference, not_q18, other_engine, other_engine_unset))


def test_a_throughput_stream_number_never_matches_a_power_reference_stream(reference_dir) -> None:
    collided = _decide("tpcds", "3", 7, generation=QueryGeneration(seed=77, streams_index=1))
    throughput = _decide("tpcds", "3", THROUGHPUT_STREAM_COUNT, generation=QueryGeneration(seed=42, streams_index=1))
    wrong = _decide("tpcds", "3", 7, generation=QueryGeneration(seed=42, streams_index=1))

    assert collided.check == "invariant" and collided.bound == "exactly 7"
    assert throughput.is_valid and throughput.check == "exact" and throughput.streams_index == 1
    assert not wrong.is_valid and wrong.check == "exact"


def test_a_wrong_invariant_count_fails_the_row_and_the_run(reference_dir) -> None:
    result = _decide("tpcds", "93", 99, generation=QueryGeneration(seed=12345, streams_index=2))
    record = row_count_validation_record(result, 99)
    rolled, reason = row_evidence_roll_up(
        [{"run_type": "measurement", "row_count_validation": record}], reference_exists=True
    )

    assert not result.is_valid and result.check == "invariant"
    assert record["status"] == "FAILED" and record["check"] == "invariant"
    assert rolled == "FAILED" and "failed" in reason
    assert "sample of 521 draws" in result.error_message
    assert current_datagen_stamp("tpcds")["base_constants_hash"][:12] in result.error_message
    assert len(result.error_message) < 500


def test_an_empty_must_return_rows_answer_fails_the_row(reference_dir) -> None:
    result = _decide("tpcds", "2", 0, generation=QueryGeneration(seed=999))

    assert not result.is_valid and result.check == "never_empty" and result.bound == "at least 1 row"


def test_an_injected_dropped_limit_fails_the_row_before_any_other_check(reference_dir) -> None:
    result = _decide("tpcds", "1", 250, generation=QueryGeneration(seed=1001))

    assert not result.is_valid and result.check == "structural" and result.bound == "at most 100"
    one_row = _decide("tpcds", "13", 4, generation=QueryGeneration(seed=1))
    assert not one_row.is_valid and one_row.bound == "exactly 1"


def test_a_stamp_mismatch_is_a_documented_skip_and_structural_checks_still_run(reference_dir) -> None:
    other = "f" * 64
    skipped = _decide("tpcds", "2", 2500, generation=QueryGeneration(seed=1001), run_data_stamp=other)
    failed = _decide("tpcds", "1", 250, generation=QueryGeneration(seed=1001), run_data_stamp=other)
    record = row_count_validation_record(skipped, 2500)

    assert skipped.is_valid and record["status"] == "SKIPPED"
    assert row_count_skip_is_documented(record) and record["warning"].startswith("reference data differs:")
    assert not failed.is_valid and failed.check == "structural"
    rolled, reason = row_evidence_roll_up(
        [{"run_type": "measurement", "row_count_validation": record}], reference_exists=True
    )
    assert rolled == NO_REFERENCE_VALIDATION_STATUS and "reference data differs" in reason


def test_a_changed_query_generation_is_a_documented_skip(reference_dir) -> None:
    skipped = _decide("tpcds", "2", 2500, generation=QueryGeneration(seed=1001), run_query_generation_hash="0" * 64)

    assert skipped.is_valid and skipped.warning_message.startswith("reference data differs:")


def test_a_scale_without_a_reference_is_unvalidated_but_structural_checks_run(reference_dir) -> None:
    unvalidated = _decide("tpch", "2", 100, scale=10.0)
    failed = _decide("tpch", "3", 11, scale=10.0)

    assert unvalidated.unvalidated and unvalidated.check == "structural"
    assert not failed.is_valid and failed.bound == "at most 10"


@pytest.mark.parametrize("actual", [5, 6])
def test_scale_independent_check_records_the_reference_actually_used(reference_dir, actual) -> None:
    result = _decide("tpch", "1", actual, scale=10.0)
    rows = [{"row_count_validation": row_count_validation_record(result, actual)}]

    record = stream_checks.stream_checks_record("tpch", 10.0, rows)
    reference = stream_checks.reference_for("tpch", 1.0)
    assert result.check == "exact"
    assert record["checks"] == {"exact": 1}
    assert record["references"][0]["scale_factor"] == 1.0
    assert record["references"][0]["sha256"] == reference.file_sha256
    assert record["references"][0]["file"] == "tpch_row_counts_sf1.json"


@pytest.mark.parametrize("actual", [5, 6])
def test_scale_independent_reference_does_not_check_a_different_query_generation(reference_dir, actual) -> None:
    result = _decide("tpch", "1", actual, scale=10.0, run_query_generation_hash="0" * 64)
    evidence = row_count_validation_record(result, actual)
    record = stream_checks.stream_checks_record("tpch", 10.0, [{"row_count_validation": evidence}])

    assert evidence["status"] == "SKIPPED"
    assert evidence["warning"].startswith("reference data differs:")
    assert not record or ("exact" not in record["checks"] and not record["references"])


def test_the_enumerated_tpch_ranges_apply_at_scale_one_only(reference_dir) -> None:
    inside = _decide("tpch", "13", 42, generation=QueryGeneration(seed=3))
    outside = _decide("tpch", "13", 43, generation=QueryGeneration(seed=3))
    loose_inside = _decide("tpch", "16", 5, generation=QueryGeneration(seed=9))
    other_scale = _decide("tpch", "13", 7, scale=0.01, generation=QueryGeneration(seed=3))

    assert inside.is_valid and inside.check == "range" and inside.bound == "41 to 42"
    assert not outside.is_valid and outside.check == "range"
    assert loose_inside.is_valid and loose_inside.check == "range"
    assert other_scale.check == "never_empty"


def test_the_tpch_default_parameters_are_checked_exactly(reference_dir) -> None:
    exact = _decide("tpch", "1", 4)
    wrong = _decide("tpch", "1", 3)

    assert exact.check == "exact" and exact.seed is None
    assert not wrong.is_valid and wrong.check == "exact"


def test_an_unconstrained_statement_records_a_documented_parameter_sensitive_skip(reference_dir) -> None:
    result = _decide("tpcds", "31", 17, generation=QueryGeneration(seed=31))
    record = row_count_validation_record(result, 17)

    assert result.is_valid and record["status"] == "SKIPPED"
    assert row_count_skip_is_documented(record) and record["warning"].startswith("parameter sensitive:")
    assert record["seed"] == 31 and record["streams_index"] is None and "check" not in record


def test_refreshed_data_runs_the_must_return_rows_check_and_no_base_data_count(reference_dir) -> None:
    moved_invariant = _decide("tpch", "1", 3, data_refreshed=True)
    moved_range = _decide("tpch", "13", 43, data_refreshed=True)
    moved_tpcds_invariant = _decide("tpcds", "3", 9, generation=QueryGeneration(seed=42), data_refreshed=True)
    empty = _decide("tpch", "13", 0, data_refreshed=True)

    for result in (moved_invariant, moved_range, moved_tpcds_invariant):
        assert result.is_valid and result.check == "never_empty" and result.bound == "at least 1 row"
    assert not empty.is_valid and empty.check == "never_empty"


def test_refreshed_data_skips_exact_range_and_unconstrained_counts_with_a_documented_reason(reference_dir) -> None:
    unconstrained = _decide("tpch", "2", 99, data_refreshed=True)
    no_reference = _decide("tpch", "2", 99, scale=10.0, data_refreshed=True)
    other_stamp = _decide("tpch", "1", 99, run_data_stamp="f" * 64, data_refreshed=True)

    for result in (unconstrained, no_reference, other_stamp):
        record = row_count_validation_record(result, 99)
        assert result.is_valid and record["status"] == "SKIPPED"
        assert record["warning"].startswith("data refreshed:") and row_count_skip_is_documented(record)


@pytest.mark.parametrize(
    ("suite", "query", "rows", "generation"),
    [
        ("tpcds", "2", 2500, QueryGeneration(seed=1001)),
        ("tpcds", "93", 100, QueryGeneration(seed=5)),
        ("tpcds", "2", 3, QueryGeneration(seed=5)),
        ("tpcds", "4", 17, QueryGeneration(seed=5)),
        ("tpcds", "1", 250, QueryGeneration(seed=5)),
        ("tpch", "13", 42, QueryGeneration(seed=3)),
        ("tpch", "2", 100, QueryGeneration(seed=None)),
    ],
)
def test_every_decision_round_trips_through_the_evidence_contract(
    reference_dir, suite, query, rows, generation
) -> None:
    result = _decide(suite, query, rows, generation=generation)
    record = row_count_validation_record(result, rows)
    normalized = normalize_row_count_validation(record, rows_returned=rows)

    assert normalized["status"] == record["status"]
    assert normalized["seed"] == generation.seed
    assert len(record.get("error", "")) <= 500 and len(record.get("warning", "")) <= 500


def test_a_pass_by_range_or_must_return_rows_stays_passed(reference_dir) -> None:
    record = row_count_validation_record(_decide("tpcds", "2", 3, generation=QueryGeneration(seed=5)), 3)
    normalized = normalize_row_count_validation(record, rows_returned=3)

    assert record["status"] == "PASSED" and record["check"] == "never_empty" and record["expected"] is None
    assert normalized["status"] == "PASSED" and normalized["bound"] == "at least 1 row"


def test_a_run_that_passed_a_check_rolls_up_passed(reference_dir) -> None:
    rows = [
        {
            "run_type": "measurement",
            "row_count_validation": row_count_validation_record(
                _decide("tpcds", query, rows, generation=QueryGeneration(seed=5)), rows
            ),
        }
        for query, rows in (("2", 3), ("93", 100), ("4", 12))
    ]

    status, _ = row_evidence_roll_up(rows, reference_exists=True)
    record = stream_checks.stream_checks_record("tpcds", 1.0, rows)

    assert status == PASSED_VALIDATION_STATUS
    assert record["checks"] == {"invariant": 1, "never_empty": 1, "structural": 1}
    assert record["references"][0]["sample_draws"] == 521
    assert record["references"][0]["data_stamp"] == compute_base_constants_hash("tpcds")


def test_a_reference_that_did_not_apply_is_not_listed_as_evidence(reference_dir) -> None:
    rows = [
        {
            "run_type": "measurement",
            "row_count_validation": row_count_validation_record(
                _decide("tpcds", "4", 12, run_data_stamp="0" * 64, generation=QueryGeneration(seed=5)), 12
            ),
        },
        {
            "run_type": "measurement",
            "row_count_validation": row_count_validation_record(
                _decide("tpcds", "4", 12, data_refreshed=True, generation=QueryGeneration(seed=5)), 12
            ),
        },
    ]

    record = stream_checks.stream_checks_record("tpcds", 1.0, rows)

    assert record["references"] == []
    assert set(record["checks"]) == {"structural"}


def test_a_differs_skip_beside_unvalidated_rows_is_not_validated(reference_dir) -> None:
    differs = row_count_validation_record(
        _decide("tpcds", "4", 12, run_data_stamp="0" * 64, generation=QueryGeneration(seed=5)), 12
    )
    unvalidated = row_count_validation_record(_decide("tpcds", "14", 7, generation=QueryGeneration(seed=5)), 7)
    rows = [{"run_type": "measurement", "row_count_validation": value} for value in (differs, unvalidated)]

    status, _ = row_evidence_roll_up(rows, reference_exists=True)
    only_differs, reason = row_evidence_roll_up(rows[:1], reference_exists=True)

    assert differs["status"] == "SKIPPED" and unvalidated["status"] == "UNVALIDATED"
    assert status == NOT_VALIDATED_VALIDATION_STATUS
    assert only_differs == NO_REFERENCE_VALIDATION_STATUS and "reference data differs" in reason


def test_an_unestablished_data_stamp_keeps_the_tpch_answer_set_check() -> None:
    stream_checks.clear_reference_cache()
    reference = stream_checks.reference_for("tpch", 1.0)
    default = reference.exact_stream(None, None)
    statement = next(query for query in sorted(default.row_counts, key=int) if query not in {"2", "11", "16"})
    expected = default.row_counts[statement]

    unestablished = decide_row_count("tpch", statement, expected, 1.0, run_data_stamp="")
    wrong = decide_row_count("tpch", statement, expected + 1, 1.0, run_data_stamp="")
    seeded = decide_row_count(
        "tpch", statement, expected + 1, 1.0, run_data_stamp="", generation=QueryGeneration(seed=7)
    )
    established_other = decide_row_count("tpch", statement, expected + 1, 1.0, run_data_stamp="f" * 64)

    assert unestablished.is_valid and unestablished.check == "exact" and unestablished.expected_row_count == expected
    assert not wrong.is_valid and wrong.check == "exact"
    assert (
        seeded.is_valid
        and seeded.validation_mode.value == "skip"
        and "reference data differs" in seeded.warning_message
    )
    assert established_other.is_valid and "reference data differs" in established_other.warning_message


def test_stream_checks_are_not_defined_for_other_benchmarks(reference_dir) -> None:
    with pytest.raises(ValueError):
        decide_row_count("ssb", "1.1", 5, 1.0)
