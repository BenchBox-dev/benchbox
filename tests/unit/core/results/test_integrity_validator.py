from __future__ import annotations

import copy
import glob
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from benchbox.core.results.benchmark_specs import LEGACY_ALIASES, get_spec
from benchbox.core.results.integrity_validator import (
    CheckCategory,
    CheckStatus,
    IntegrityReport,
    ResultIntegrityValidator,
    validate_directory,
    validate_file,
)
from benchbox.core.results.models import BenchmarkResults
from benchbox.core.results.schema import build_result_payload

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


RESULTS_DIR = Path("benchmark_runs/results")


def _make_valid_tpch_result(**overrides: Any) -> dict[str, Any]:
    queries = []
    for qid in range(1, 23):
        for iteration in range(3):
            queries.append(
                {
                    "id": str(qid),
                    "ms": 100.0 + qid * 10 + iteration,
                    "rows": 100,
                    "iter": iteration,
                    "stream": 0,
                    "run_type": "measurement" if iteration > 0 else "warmup",
                    "status": "SUCCESS",
                }
            )

    result: dict[str, Any] = {
        "version": "2.1",
        "run": {
            "id": "test-001",
            "timestamp": "2026-01-01T12:00:00",
            "total_duration_ms": 5000.0,
            "query_time_ms": 4000.0,
            "iterations": 3,
            "streams": 1,
        },
        "benchmark": {
            "id": "tpch",
            "name": "TPC-H",
            "scale_factor": 1.0,
        },
        "platform": {"name": "DuckDB"},
        "config": {"mode": "standard"},
        "summary": {
            "queries": {"total": 66, "passed": 66, "failed": 0},
            "timing": {
                "total_ms": 5000.0,
                "avg_ms": 150.0,
                "min_ms": 110.0,
                "max_ms": 330.0,
                "geometric_mean_ms": 145.0,
                "p90_ms": 280.0,
                "p95_ms": 300.0,
                "p99_ms": 320.0,
                "stdev_ms": 50.0,
            },
            "tpc_metrics": {"power_at_size": 50000.0},
        },
        "phases": {
            "data_generation": {"status": "SUCCESS"},
            "schema_creation": {"status": "SUCCESS"},
            "data_loading": {"status": "SUCCESS", "duration_ms": 1200.0},
            "power_test": {"status": "COMPLETED"},
        },
        "queries": queries,
        "tables": [
            {"name": "customer", "rows": 150000},
            {"name": "lineitem", "rows": 6001215},
            {"name": "nation", "rows": 25},
            {"name": "orders", "rows": 1500000},
            {"name": "part", "rows": 200000},
            {"name": "partsupp", "rows": 800000},
            {"name": "region", "rows": 5},
            {"name": "supplier", "rows": 10000},
        ],
        "execution": {"type": "sql"},
        "environment": {"os": "linux"},
        "export": {"format": "json"},
    }
    for key, value in overrides.items():
        result[key] = value
    return result


def _find_latest_per_benchmark() -> dict[str, Path]:
    files = glob.glob(str(RESULTS_DIR / "*_sf1_duckdb_*_2026*.json"))
    benchmarks: dict[str, Path] = {}
    for f in files:
        path = Path(f)
        with open(path, encoding="utf-8") as fp:
            data = json.load(fp)
        bid = data.get("benchmark", {}).get("id", "unknown")
        canonical = LEGACY_ALIASES.get(bid, bid)
        if canonical not in benchmarks or os.path.getmtime(f) > os.path.getmtime(str(benchmarks[canonical])):
            benchmarks[canonical] = path
    return benchmarks


_LATEST_BY_BENCHMARK = _find_latest_per_benchmark() if RESULTS_DIR.is_dir() else {}


def _reference_file_ids() -> list[str]:
    return sorted(_LATEST_BY_BENCHMARK.keys())


@pytest.mark.skipif(
    not RESULTS_DIR.is_dir(),
    reason="benchmark_runs/results/ not present",
)
class TestIntegrityValidatorReferenceFiles:
    @pytest.mark.parametrize("benchmark_id", _reference_file_ids())
    def test_reference_file_does_not_fail(self, benchmark_id: str) -> None:
        path = _LATEST_BY_BENCHMARK[benchmark_id]
        report = validate_file(path)
        assert report.overall_status != CheckStatus.FAIL, f"{path.name} ({benchmark_id}) has FAILs: " + "; ".join(
            c.message for c in report.checks if c.status == CheckStatus.FAIL
        )

    def test_tpch_passes_sf1_row_counts(self) -> None:
        path = _LATEST_BY_BENCHMARK.get("tpch")
        if path is None:
            pytest.skip("No tpch reference file")
        report = validate_file(path)
        row_check = next((c for c in report.checks if c.name == "sf1_row_counts"), None)
        assert row_check is not None, "sf1_row_counts check not found"
        assert row_check.status == CheckStatus.PASS

    def test_transaction_primitives_passes_despite_failures(self) -> None:
        path = _LATEST_BY_BENCHMARK.get("transaction_primitives")
        if path is None:
            pytest.skip("No transaction_primitives reference file")
        report = validate_file(path)
        assert report.overall_status != CheckStatus.FAIL
        rate_check = next((c for c in report.checks if c.name == "success_rate"), None)
        assert rate_check is not None
        assert rate_check.status == CheckStatus.PASS

    def test_legacy_alias_resolves_to_correct_spec(self) -> None:

        for alias, canonical in LEGACY_ALIASES.items():
            spec = get_spec(alias)
            assert spec is not None, f"No spec found for alias {alias}"
            assert spec.benchmark_id == canonical, (
                f"Alias {alias} resolved to {spec.benchmark_id}, expected {canonical}"
            )


class TestIntegrityValidatorSyntheticData:
    def test_missing_required_key(self) -> None:
        data = _make_valid_tpch_result()
        del data["queries"]
        validator = ResultIntegrityValidator()
        report = validator.validate(data)
        assert report.overall_status == CheckStatus.FAIL
        schema_check = next(c for c in report.checks if c.name == "schema_v2")
        assert schema_check.status == CheckStatus.FAIL

    def test_query_count_math_wrong(self) -> None:
        data = _make_valid_tpch_result()
        data["summary"]["queries"] = {"total": 100, "passed": 50, "failed": 30}
        validator = ResultIntegrityValidator()
        report = validator.validate(data)
        check = next(c for c in report.checks if c.name == "query_count_math")
        assert check.status == CheckStatus.FAIL

    def test_negative_timing(self) -> None:
        data = _make_valid_tpch_result()
        data["summary"]["timing"]["avg_ms"] = -1.0
        validator = ResultIntegrityValidator()
        report = validator.validate(data)
        check = next(c for c in report.checks if c.name == "timing_non_negative")
        assert check.status == CheckStatus.FAIL

    def test_percentile_inversion(self) -> None:
        data = _make_valid_tpch_result()
        data["summary"]["timing"]["p90_ms"] = 300.0
        data["summary"]["timing"]["p95_ms"] = 200.0
        data["summary"]["timing"]["p99_ms"] = 320.0
        validator = ResultIntegrityValidator()
        report = validator.validate(data)
        check = next(c for c in report.checks if c.name == "percentile_ordering")
        assert check.status == CheckStatus.FAIL

    def test_invalid_phase_status(self) -> None:
        data = _make_valid_tpch_result()
        data["phases"]["power_test"]["status"] = "INVALID"
        validator = ResultIntegrityValidator()
        report = validator.validate(data)
        check = next(c for c in report.checks if c.name == "phase_status_values")
        assert check.status == CheckStatus.FAIL

    def test_query_entry_missing_field(self) -> None:
        data = _make_valid_tpch_result()
        del data["queries"][0]["ms"]
        validator = ResultIntegrityValidator()
        report = validator.validate(data)
        check = next(c for c in report.checks if c.name == "query_entry_fields")
        assert check.status == CheckStatus.FAIL

    def test_query_ms_negative(self) -> None:
        data = _make_valid_tpch_result()
        data["queries"][0]["ms"] = -5.0
        validator = ResultIntegrityValidator()
        report = validator.validate(data)
        check = next(c for c in report.checks if c.name == "query_ms_non_negative")
        assert check.status == CheckStatus.FAIL

    def test_missing_query_ids(self) -> None:
        data = _make_valid_tpch_result()

        data["queries"] = [q for q in data["queries"] if int(q["id"]) <= 11]
        validator = ResultIntegrityValidator()
        report = validator.validate(data)
        check = next(c for c in report.checks if c.name == "expected_query_ids")
        assert check.status == CheckStatus.FAIL

    def test_no_measurement_queries(self) -> None:
        data = _make_valid_tpch_result()
        for q in data["queries"]:
            q["iter"] = 0
            q["run_type"] = "warmup"
        validator = ResultIntegrityValidator()
        report = validator.validate(data)
        check = next(c for c in report.checks if c.name == "measurement_queries_present")
        assert check.status == CheckStatus.FAIL

    def test_missing_tables_object(self) -> None:
        data = _make_valid_tpch_result()
        del data["tables"]
        validator = ResultIntegrityValidator()
        report = validator.validate(data)
        check = next(c for c in report.checks if c.name == "tables_object")
        assert check.status == CheckStatus.WARN

    def test_power_phase_failed(self) -> None:
        data = _make_valid_tpch_result()
        data["phases"]["power_test"]["status"] = "FAILED"
        validator = ResultIntegrityValidator()
        report = validator.validate(data)
        check = next(c for c in report.checks if c.name == "power_phase_completed")
        assert check.status == CheckStatus.WARN

    def test_tpc_metrics_missing(self) -> None:
        data = _make_valid_tpch_result()
        del data["summary"]["tpc_metrics"]
        validator = ResultIntegrityValidator()
        report = validator.validate(data)
        check = next(c for c in report.checks if c.name == "tpc_metrics")
        assert check.status == CheckStatus.INFO

        assert report.overall_status == CheckStatus.PASS

    def test_avg_exceeds_max(self) -> None:
        data = _make_valid_tpch_result()
        data["summary"]["timing"]["avg_ms"] = 500.0
        data["summary"]["timing"]["max_ms"] = 330.0
        validator = ResultIntegrityValidator()
        report = validator.validate(data)
        check = next(c for c in report.checks if c.name == "avg_between_min_max")
        assert check.status == CheckStatus.FAIL

    def test_geomean_outside_range(self) -> None:
        data = _make_valid_tpch_result()
        data["summary"]["timing"]["geometric_mean_ms"] = 50.0
        validator = ResultIntegrityValidator()
        report = validator.validate(data)
        check = next(c for c in report.checks if c.name == "geomean_plausible")
        assert check.status == CheckStatus.FAIL

    def test_wrong_sf1_row_counts(self) -> None:
        data = _make_valid_tpch_result()

        for t in data["tables"]:
            if t["name"] == "lineitem":
                t["rows"] = 1000
        validator = ResultIntegrityValidator()
        report = validator.validate(data)
        check = next(c for c in report.checks if c.name == "sf1_row_counts")
        assert check.status == CheckStatus.FAIL

    def test_sf1_missing_tables_fails(self) -> None:
        data = _make_valid_tpch_result()

        data["tables"] = [t for t in data["tables"] if t["name"] != "lineitem"]
        validator = ResultIntegrityValidator()
        report = validator.validate(data)
        check = next(c for c in report.checks if c.name == "sf1_row_counts")
        assert check.status == CheckStatus.FAIL
        assert "missing" in check.message.lower()

    @pytest.mark.parametrize("transform", [str.upper, str.lower, str.title], ids=["upper", "lower", "title"])
    def test_sf1_row_counts_match_table_names_case_insensitively(self, transform: Any) -> None:
        data = _make_valid_tpch_result()
        for t in data["tables"]:
            t["name"] = transform(t["name"])
        report = ResultIntegrityValidator().validate(data)
        check = next(c for c in report.checks if c.name == "sf1_row_counts")
        assert check.status == CheckStatus.PASS

    def test_sf1_row_counts_case_insensitive_dict_tables(self) -> None:
        data = _make_valid_tpch_result()
        data["tables"] = {t["name"].upper(): {"rows": t["rows"]} for t in data["tables"]}
        report = ResultIntegrityValidator().validate(data)
        check = next(c for c in report.checks if c.name == "sf1_row_counts")
        assert check.status == CheckStatus.PASS

    def test_sf1_row_counts_uppercase_wrong_count_still_fails(self) -> None:
        data = _make_valid_tpch_result()
        for t in data["tables"]:
            t["name"] = t["name"].upper()
            if t["name"] == "LINEITEM":
                t["rows"] = 1000
        report = ResultIntegrityValidator().validate(data)
        check = next(c for c in report.checks if c.name == "sf1_row_counts")
        assert check.status == CheckStatus.FAIL
        assert "lineitem" in check.details["mismatches"]

    def test_sf1_row_counts_uppercase_missing_table_still_fails(self) -> None:
        data = _make_valid_tpch_result()
        data["tables"] = [{**t, "name": t["name"].upper()} for t in data["tables"] if t["name"] != "lineitem"]
        report = ResultIntegrityValidator().validate(data)
        check = next(c for c in report.checks if c.name == "sf1_row_counts")
        assert check.status == CheckStatus.FAIL
        assert check.details["missing"] == ["lineitem"]

    def test_required_keys_accept_result_schema_version_without_version(self) -> None:
        data = _make_valid_tpch_result()
        data["result_schema_version"] = data.pop("version")
        report = ResultIntegrityValidator().validate(data)
        check = next(c for c in report.checks if c.name == "required_keys")
        assert check.status == CheckStatus.PASS
        assert report.overall_status == CheckStatus.PASS

    def test_required_keys_accept_legacy_version_alone(self) -> None:
        report = ResultIntegrityValidator().validate(_make_valid_tpch_result())
        check = next(c for c in report.checks if c.name == "required_keys")
        assert check.status == CheckStatus.PASS

    @pytest.mark.parametrize("key", ["run", "benchmark", "platform", "config", "summary", "phases", "queries"])
    def test_required_keys_still_fail_when_truly_required_key_missing(self, key: str) -> None:
        data = _make_valid_tpch_result()
        data["result_schema_version"] = data.pop("version")
        del data[key]
        report = ResultIntegrityValidator().validate(data)
        assert report.overall_status == CheckStatus.FAIL

    @pytest.mark.parametrize("key", ["execution", "environment", "export"])
    def test_required_keys_check_fails_on_missing_section(self, key: str) -> None:
        data = _make_valid_tpch_result()
        data["result_schema_version"] = data.pop("version")
        del data[key]
        report = ResultIntegrityValidator().validate(data)
        check = next(c for c in report.checks if c.name == "required_keys")
        assert check.status == CheckStatus.FAIL
        assert key in check.details["missing"]

    def test_required_keys_fail_without_any_schema_version(self) -> None:
        data = _make_valid_tpch_result()
        del data["version"]
        report = ResultIntegrityValidator().validate(data)
        assert report.overall_status == CheckStatus.FAIL

    def test_partial_phase_status_accepted(self) -> None:
        data = _make_valid_tpch_result()
        data["phases"]["power_test"]["status"] = "PARTIAL"
        report = ResultIntegrityValidator().validate(data)
        check = next(c for c in report.checks if c.name == "phase_status_values")
        assert check.status == CheckStatus.PASS

    def test_timing_outlier(self) -> None:
        data = _make_valid_tpch_result()
        data["queries"][0]["ms"] = 2_000_000
        validator = ResultIntegrityValidator()
        report = validator.validate(data)
        check = next(c for c in report.checks if c.name == "timing_outliers")
        assert check.status == CheckStatus.WARN

    def test_load_time_zero(self) -> None:
        data = _make_valid_tpch_result()
        data["phases"]["data_loading"]["duration_ms"] = 0
        validator = ResultIntegrityValidator()
        report = validator.validate(data)
        check = next(c for c in report.checks if c.name == "load_time_nonzero")
        assert check.status == CheckStatus.WARN

    def test_high_failure_exempt(self) -> None:
        data = _make_valid_tpch_result()
        data["benchmark"]["id"] = "transaction_primitives"
        data["summary"]["queries"] = {"total": 100, "passed": 5, "failed": 95}
        validator = ResultIntegrityValidator()
        report = validator.validate(data)
        check = next(c for c in report.checks if c.name == "success_rate")
        assert check.status == CheckStatus.PASS

    def test_duplicate_execution(self) -> None:
        data = _make_valid_tpch_result()

        dupe = copy.deepcopy(data["queries"][0])
        data["queries"].append(dupe)
        validator = ResultIntegrityValidator()
        report = validator.validate(data)
        check = next(c for c in report.checks if c.name == "no_duplicate_executions")
        assert check.status == CheckStatus.WARN

    def test_passed_method(self) -> None:
        data = _make_valid_tpch_result()
        validator = ResultIntegrityValidator()
        report = validator.validate(data)
        assert report.passed()

    def test_has_warnings_method(self) -> None:
        data = _make_valid_tpch_result()
        del data["tables"]
        validator = ResultIntegrityValidator()
        report = validator.validate(data)
        assert report.has_warnings()

    def test_validate_file(self, tmp_path: Path) -> None:
        data = _make_valid_tpch_result()
        filepath = tmp_path / "test_result.json"
        filepath.write_text(json.dumps(data))
        report = validate_file(filepath)
        assert report.passed()
        assert report.file == str(filepath)

    def test_validate_directory(self, tmp_path: Path) -> None:
        for i in range(3):
            data = _make_valid_tpch_result()
            filepath = tmp_path / f"result_{i}.json"
            filepath.write_text(json.dumps(data))

        (tmp_path / "result_0.plans.json").write_text("{}")

        (tmp_path / "result_0.override.json").write_text("{}")
        reports = validate_directory(tmp_path)
        assert len(reports) == 3
        assert all(r.passed() for r in reports)

    def test_directory_reports_conflicting_results_and_continues(self, tmp_path):
        data = _make_valid_tpch_result()
        inventory = {"schema_version": "1", "bundles": []}
        files = {
            "inventory": inventory,
            "both": {**data, **inventory},
            "conflict": {**data, "version": "2.7", "result_schema_version": "2.12"},
            "malformed": {**inventory, "benchmark": None},
            "tpcdi": {**data, "benchmark": {**data["benchmark"], "id": "tpcdi"}, "result_schema_version": "2.12"},
            "bad_alias": {**data, "version": "broken", "result_schema_version": "2.12"},
            "valid": data,
        }
        for name, payload in files.items():
            (tmp_path / f"{name}.json").write_text(json.dumps(payload))
        assert {Path(r.file).stem: r.overall_status for r in validate_directory(tmp_path)} == {
            "both": CheckStatus.FAIL,
            "malformed": CheckStatus.FAIL,
            "tpcdi": CheckStatus.FAIL,
            "bad_alias": CheckStatus.FAIL,
            "conflict": CheckStatus.FAIL,
            "valid": CheckStatus.PASS,
        }

    def test_non_vector_table_counts_allow_integral_numbers(self):
        data = _make_valid_tpch_result()
        nation = next(table for table in data["tables"] if table["name"] == "nation")
        for count, expected in [(25.0, CheckStatus.PASS), (25.1, CheckStatus.FAIL), (True, CheckStatus.FAIL)]:
            nation["rows"] = count
            report = ResultIntegrityValidator().validate(data)
            assert next(c for c in report.checks if c.name == "sf1_row_counts").status == expected

    def test_validate_directory_bad_json(self, tmp_path: Path) -> None:
        (tmp_path / "bad.json").write_text("not json")
        reports = validate_directory(tmp_path)
        assert len(reports) == 1
        assert reports[0].overall_status == CheckStatus.FAIL

    def test_validate_file_bad_json(self, tmp_path: Path) -> None:
        bad_file = tmp_path / "bad.json"
        bad_file.write_text("not json")
        report = validate_file(bad_file)
        assert report.overall_status == CheckStatus.FAIL
        assert report.checks[0].name == "file_readable"


class TestBenchmarkSpecPins:
    def test_clickbench_hits_matches_generator_at_sf1(self) -> None:
        from benchbox.core.clickbench.generator import ClickBenchDataGenerator

        generator = ClickBenchDataGenerator(scale_factor=1.0)
        assert get_spec("clickbench").sf1_row_counts == {"hits": generator.base_records} == {"hits": 1_000_000}

    def test_joinorder_counts_match_pinned_imdb_manifest(self) -> None:
        from benchbox.core.data_fetch import load_manifest
        from benchbox.core.joinorder import benchmark as joinorder_benchmark

        manifest = load_manifest(joinorder_benchmark.JoinOrderBenchmark.data_manifest_path)
        assert get_spec("joinorder").sf1_row_counts == {t.name: t.row_count for t in manifest.tables}

    def test_flightdata_reference_tables_match_shipped_reference_data(self) -> None:
        import csv

        import benchbox.core.flightdata as flightdata

        reference_dir = Path(flightdata.__file__).parent / "reference_data"
        counts = get_spec("flightdata").sf1_row_counts
        for table in ("airlines", "airports"):
            with open(reference_dir / f"{table}.csv", encoding="utf-8", newline="") as handle:
                assert counts[table] == sum(1 for _ in csv.DictReader(handle))

    def test_flightdata_flights_pinned_to_bts_2021_08_through_2024_12(self) -> None:
        assert get_spec("flightdata").sf1_row_counts["flights"] == 23_437_547


def _make_vector_search_result() -> BenchmarkResults:
    from benchbox.utils.datagen_version import compute_datagen_identity_hash

    query_results = [
        {
            "query_id": f"Q{i}",
            "execution_time_ms": 100.0 + i * 10,
            "rows_returned": 10,
            "status": "SUCCESS",
            "iteration": 1,
            "stream_id": 0,
            "run_type": "measurement",
        }
        for i in range(1, 7)
    ]
    return BenchmarkResults(
        benchmark_name="vector_search",
        platform="duckdb",
        scale_factor=1.0,
        execution_id="vector-001",
        vector_dimensions=128,
        data_generator_backend="legacy",
        data_generation_hash=compute_datagen_identity_hash(
            "vector_search", {"options": {"dimensions": 128}}, backend="legacy"
        ),
        timestamp=datetime(2026, 1, 1),
        duration_seconds=5.0,
        total_queries=6,
        successful_queries=6,
        failed_queries=0,
        query_results=query_results,
        table_statistics={"vectors": 1000000, "vector_queries": 100},
        execution_metadata={
            "mode": "standard",
            "phase_status": {"power_test": {"status": "COMPLETED"}},
        },
    )


class TestVectorSearchExportIntegrity:
    def test_export_normalizes_query_ids(self) -> None:
        payload = build_result_payload(_make_vector_search_result())
        assert [q["id"] for q in payload["queries"]] == ["1", "2", "3", "4", "5", "6"]

    def test_complete_export_passes_expected_query_ids(self) -> None:
        payload = build_result_payload(_make_vector_search_result())
        payload["export"] = {"format": "json"}
        report = ResultIntegrityValidator().validate(payload)
        check = next(c for c in report.checks if c.name == "expected_query_ids")
        assert check.status == CheckStatus.PASS
        assert check.message.startswith("6/6 expected query IDs found")
        assert report.overall_status == CheckStatus.PASS

    def test_skipped_queries_satisfy_count_math(self) -> None:
        data = _make_valid_tpch_result()
        data["summary"]["queries"] = {"total": 6, "passed": 5, "failed": 0, "skipped": 1}
        report = ResultIntegrityValidator().validate(data)
        check = next(c for c in report.checks if c.name == "query_count_math")
        assert check.status == CheckStatus.PASS

    def test_skipped_queries_discounted_from_success_rate(self) -> None:
        data = _make_valid_tpch_result()
        data["summary"]["queries"] = {"total": 6, "passed": 5, "failed": 0, "skipped": 1}
        report = ResultIntegrityValidator().validate(data)
        check = next(c for c in report.checks if c.name == "success_rate")
        assert check.status == CheckStatus.PASS

    @pytest.mark.parametrize("benchmark_id", ["tpch", "vector_search", "tpchavoc", "unknown_benchmark"])
    def test_all_skipped_queries_do_not_pass_success_rate(self, benchmark_id: str) -> None:
        if benchmark_id == "vector_search":
            data = build_result_payload(_make_vector_search_result())
            data["export"] = {"format": "json"}
        else:
            data = _make_valid_tpch_result()
            data["benchmark"]["id"] = benchmark_id
        for query in data["queries"]:
            query["status"] = "SKIPPED"
        total = len(data["queries"])
        data["summary"]["queries"] = {"total": total, "passed": 0, "failed": 0, "skipped": total}

        report = ResultIntegrityValidator().validate(data)
        check = next(c for c in report.checks if c.name == "success_rate")
        assert check.status == CheckStatus.FAIL
        assert report.overall_status == CheckStatus.FAIL


def _tpcds_sf1_tables(*, with_dbgen_version: bool) -> list[dict[str, Any]]:
    spec = get_spec("tpcds")
    return [
        {"name": name, "rows": rows}
        for name, rows in spec.sf1_row_counts.items()
        if with_dbgen_version or name != "dbgen_version"
    ]


def _sf1_row_check(backend: str | None, *, with_dbgen_version: bool) -> Any:
    raw: dict[str, Any] = {
        "benchmark": {"id": "tpcds", "scale_factor": 1.0},
        "tables": _tpcds_sf1_tables(with_dbgen_version=with_dbgen_version),
    }
    if backend is not None:
        raw["benchmark"]["data_generator_backend"] = backend
    checks: list[Any] = []
    ResultIntegrityValidator()._check_sf1_row_counts(raw, get_spec("tpcds"), 1.0, checks)
    return next(check for check in checks if check.name == "sf1_row_counts")


def test_native_tpcds_sf1_run_without_dbgen_version_passes_row_counts() -> None:
    assert _sf1_row_check("benchbox-datagen", with_dbgen_version=False).status == CheckStatus.PASS


def test_legacy_tpcds_sf1_run_still_requires_dbgen_version() -> None:
    check = _sf1_row_check("legacy", with_dbgen_version=False)
    assert check.status == CheckStatus.FAIL
    assert "dbgen_version" in str(check.details)
    assert _sf1_row_check(None, with_dbgen_version=False).status == CheckStatus.FAIL
    assert _sf1_row_check("legacy", with_dbgen_version=True).status == CheckStatus.PASS


def test_native_tpcds_sf1_run_still_fails_when_another_table_is_missing() -> None:
    raw = {
        "benchmark": {"id": "tpcds", "scale_factor": 1.0, "data_generator_backend": "benchbox-datagen"},
        "tables": [t for t in _tpcds_sf1_tables(with_dbgen_version=False) if t["name"] != "item"],
    }
    checks: list[Any] = []
    ResultIntegrityValidator()._check_sf1_row_counts(raw, get_spec("tpcds"), 1.0, checks)
    assert checks[0].status == CheckStatus.FAIL
    assert "item" in str(checks[0].details)


@pytest.mark.parametrize(
    ("vectors", "status"),
    [
        (None, CheckStatus.FAIL),
        (1, CheckStatus.FAIL),
        (104, CheckStatus.FAIL),
        (105, CheckStatus.INFO),
        (81_270, CheckStatus.INFO),
        (1_000_000, CheckStatus.INFO),
        (1_000_001, CheckStatus.FAIL),
        (34_599_983, CheckStatus.INFO),
        (34_599_984, CheckStatus.FAIL),
    ],
)
def test_vector_search_sf1_checks_possible_vector_counts(vectors: int | None, status: CheckStatus) -> None:
    tables = {"vector_queries": 100}
    if vectors is not None:
        tables["vectors"] = vectors
    checks: list[Any] = []
    ResultIntegrityValidator()._check_sf1_row_counts(
        {"benchmark": {"id": "vector_search"}, "tables": tables}, get_spec("vector_search"), 1.0, checks
    )
    assert checks[0].status == status


@pytest.mark.parametrize(
    ("width", "queries", "status"),
    [(128, 100, CheckStatus.PASS), (1536, 100, CheckStatus.FAIL), (128, 99, CheckStatus.FAIL)],
)
def test_vector_search_checks_recorded_width_and_query_count(width: int, queries: int, status: CheckStatus) -> None:
    result = _make_vector_search_result()
    result.vector_dimensions = width
    result.table_statistics["vector_queries"] = queries
    payload = build_result_payload(result)
    assert payload["benchmark"]["dimensions"] == width
    report = ResultIntegrityValidator().validate(payload)
    assert next(check for check in report.checks if check.name == "sf1_row_counts").status == status


@pytest.mark.parametrize(
    ("version", "width", "count", "expected"),
    [
        ("0.4.2", 1536, 81_270, CheckStatus.FAIL),
        ("0.4.2", None, 1_000_000, CheckStatus.PASS),
        ("0.4.3", 1536, 83_333, CheckStatus.WARN),
        ("0.4.3", 1536, 81_270, CheckStatus.WARN),
        ("0.4.3", None, 1_000_000, CheckStatus.WARN),
        ("0.4.3", None, 83_333, CheckStatus.WARN),
        ("0.3.9", None, 1_000_000, CheckStatus.FAIL),
        ("0.4.5", None, 1_000_000, CheckStatus.FAIL),
        ("0.4.4", None, 81_270, CheckStatus.FAIL),
        ("0.4.4", 1536, 81_270, CheckStatus.PASS),
        ("0.4.4", 65_536, 1_767, CheckStatus.PASS),
    ],
)
def test_vector_search_respects_generator_contract(version, width, count, expected) -> None:
    from hashlib import sha256

    from benchbox.core.results.loader import reconstruct_benchmark_results
    from benchbox.utils.datagen_version import compute_datagen_identity_hash

    result = _make_vector_search_result()
    result.data_generator_backend = "benchbox-datagen"
    result.data_generator_backend_version = version
    result.vector_dimensions = width
    if version == "0.4.2" or (width is None and version != "0.4.4"):
        identity = {
            "base_constants_hash": sha256(b"datagen-v1benchmark-datagen-v2").hexdigest(),
            "benchmark_datagen_version": 2,
            "data_generation_version": 1,
            "configuration": None,
            "generator_backend": result.data_generator_backend,
            "generator_backend_version": version,
        }
        result.data_generation_hash = sha256(
            json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
    else:
        result.data_generation_hash = compute_datagen_identity_hash(
            "vector_search",
            {"options": {"dimensions": width}},
            backend=result.data_generator_backend,
            backend_version=version,
        )
    result.table_statistics["vectors"] = count
    payload = build_result_payload(reconstruct_benchmark_results(build_result_payload(result)))
    assert payload["benchmark"].get("dimensions") == width
    report = ResultIntegrityValidator().validate(payload)
    assert next(check for check in report.checks if check.name == "sf1_row_counts").status == expected
    if version == "0.4.3":
        assert next(check for check in report.checks if check.name == "vector_dimensions").status == CheckStatus.WARN
        payload["tables"]["vector_queries"]["rows"] = 99
        report = ResultIntegrityValidator().validate(payload)
        assert next(check for check in report.checks if check.name == "sf1_row_counts").status == CheckStatus.FAIL


def test_saved_legacy_vector_results_wider_than_the_generation_limit_still_load() -> None:
    from benchbox.core.results.loader import reconstruct_benchmark_results

    result = _make_vector_search_result()
    result.data_generator_backend = "legacy"
    result.vector_dimensions = 1_048_576
    assert reconstruct_benchmark_results(build_result_payload(result)).vector_dimensions == 1_048_576


@pytest.mark.parametrize(
    ("backend", "historical", "width", "count", "expected"),
    [
        ("legacy", True, None, 1_000_000, CheckStatus.PASS),
        ("legacy", True, 1536, 83_333, CheckStatus.FAIL),
        ("legacy", False, None, 1_000_000, CheckStatus.FAIL),
    ],
)
def test_vector_search_requires_recognized_generator_evidence(backend, historical, width, count, expected) -> None:
    from hashlib import sha256

    from benchbox.core.results.loader import reconstruct_benchmark_results

    result = _make_vector_search_result()
    result.data_generator_backend = backend
    result.data_generation_hash = sha256(b"datagen-v1").hexdigest() if historical else None
    result.vector_dimensions = width
    result.table_statistics["vectors"] = count
    payload = build_result_payload(reconstruct_benchmark_results(build_result_payload(result)))
    report = ResultIntegrityValidator().validate(payload)
    assert next(check for check in report.checks if check.name == "sf1_row_counts").status == expected


@pytest.mark.parametrize(
    "writer",
    ["benchbox-pyarrow-streaming-v2", "benchbox-legacy"],
)
@pytest.mark.parametrize("group_size", [122_880, None, 4096])
def test_fixed_count_vector_parquet_evidence(writer, group_size) -> None:
    import json
    from hashlib import sha256

    from benchbox.core.results.loader import reconstruct_benchmark_results
    from benchbox.utils.datagen_version import compute_datagen_identity_hash

    result = _make_vector_search_result()
    result.data_generator_backend = "legacy"
    result.vector_dimensions = None
    historical = {
        "base_constants_hash": sha256(b"datagen-v1").hexdigest(),
        "configuration": None,
        "data_generation_version": 1,
        "parquet_writer": writer,
    }
    if group_size is not None:
        historical["parquet_row_group_size"] = group_size
    if group_size == 4096:
        result.vector_layout = {"parquet_writer": writer, "parquet_row_group_size": group_size}
    elif group_size == 122_880:
        result.vector_layout = {"parquet_writer": writer}

    result.data_generation_hash = sha256(
        json.dumps(historical, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    payload = build_result_payload(reconstruct_benchmark_results(build_result_payload(result)))
    report = ResultIntegrityValidator().validate(payload)
    assert next(check for check in report.checks if check.name == "sf1_row_counts").status == CheckStatus.PASS
    payload["benchmark"]["data_generation_hash"] = compute_datagen_identity_hash(
        "vector_search", backend="legacy", parquet_writer=writer, parquet_row_group_size=group_size
    )
    report = ResultIntegrityValidator().validate(payload)
    assert next(check for check in report.checks if check.name == "sf1_row_counts").status == CheckStatus.FAIL


@pytest.mark.parametrize("scale", ["1.0", True, -1, float("nan"), float("inf")])
def test_invalid_scale_cannot_bypass_integrity(scale) -> None:
    payload = build_result_payload(_make_vector_search_result())
    payload["benchmark"]["scale_factor"] = scale
    report = ResultIntegrityValidator().validate(payload)
    assert any(check.name == "scale_factor" and check.status == CheckStatus.FAIL for check in report.checks)


@pytest.mark.parametrize("scale", [1.0, 0.01])
@pytest.mark.parametrize("width", [None, 1_048_576])
def test_unknown_vector_backend_is_invalid_even_without_width(scale, width) -> None:
    from benchbox.core.results.loader import reconstruct_benchmark_results

    result = _make_vector_search_result()
    result.scale_factor = scale
    result.data_generator_backend = "benchbox-datagn"
    result.vector_dimensions = width
    payload = build_result_payload(result)
    report = ResultIntegrityValidator().validate(payload)
    assert any(check.name == "vector_dimensions" and check.status == CheckStatus.FAIL for check in report.checks)
    with pytest.raises(ValueError, match="data_generator_backend"):
        reconstruct_benchmark_results(payload)


@pytest.mark.parametrize("parquet", [False, True])
def test_same_cardinality_cannot_mask_a_different_vector_width(parquet) -> None:
    from benchbox.core.results.loader import reconstruct_benchmark_results
    from benchbox.utils.datagen_version import compute_datagen_identity_hash

    result = _make_vector_search_result()
    result.vector_dimensions = 65_535
    result.data_generator_backend = "benchbox-datagen"
    result.data_generator_backend_version = "0.4.4"
    result.table_statistics["vectors"] = 1767
    configuration = {"options": {"dimensions": result.vector_dimensions}}
    physical = {}
    if parquet:
        physical = {"parquet_writer": "benchbox-pyarrow-streaming-v2", "parquet_row_group_size": 4096}
        configuration["data_organization"] = {"format": "parquet", "row_group_size": 4096}
        result.vector_layout = {**physical, "data_organization": configuration["data_organization"]}
    result.data_generation_hash = compute_datagen_identity_hash(
        "vector_search",
        configuration,
        backend=result.data_generator_backend,
        backend_version=result.data_generator_backend_version,
        scale_factor=1.0,
        **physical,
    )
    payload = build_result_payload(reconstruct_benchmark_results(build_result_payload(result)))
    report = ResultIntegrityValidator().validate(payload)
    assert next(check for check in report.checks if check.name == "sf1_row_counts").status == CheckStatus.PASS
    payload["benchmark"]["dimensions"] = 65_536
    report = ResultIntegrityValidator().validate(payload)
    assert next(check for check in report.checks if check.name == "sf1_row_counts").status == CheckStatus.FAIL


@pytest.mark.parametrize("bad", [123, None])
def test_vector_reconstruction_cannot_erase_an_invalid_digest(bad):
    from benchbox.core.results.loader import reconstruct_benchmark_results

    payload = build_result_payload(_make_vector_search_result())
    payload["benchmark"].update(id=" VECTOR_SEARCH ", data_generation_hash=bad)
    with pytest.raises(ValueError, match="data_generation_hash"):
        reconstruct_benchmark_results(payload)


@pytest.mark.parametrize("scale", [0.01, 1.0000000001, 10.0])
def test_vector_cardinality_uses_the_recorded_scale_and_corpus_id(scale):
    from benchbox.core.results.loader import reconstruct_benchmark_results
    from benchbox.core.vector_search.generator import vector_count

    payload = build_result_payload(_make_vector_search_result())
    payload["benchmark"].update(id=" VECTOR_SEARCH ", scale_factor=scale)
    payload["tables"]["vectors"]["rows"] = vector_count(scale, 128)
    restored = build_result_payload(reconstruct_benchmark_results(payload))
    assert restored["benchmark"]["dimensions"] == 128
    for candidate in (payload, restored):
        report = ResultIntegrityValidator().validate(candidate)
        assert next(c for c in report.checks if c.name == "sf1_row_counts").status == CheckStatus.PASS
        candidate["tables"]["vectors"]["rows"] = 1
        report = ResultIntegrityValidator().validate(candidate)
        assert next(c for c in report.checks if c.name == "sf1_row_counts").status == CheckStatus.FAIL


def test_old_native_version_cannot_override_current_identity():
    from benchbox.utils.datagen_version import compute_datagen_identity_hash

    payload = build_result_payload(_make_vector_search_result())
    backend = "benchbox-datagen"
    payload["benchmark"].update(
        data_generator_backend=backend,
        data_generator_backend_version="0.4.2",
        dimensions=1536,
        data_generation_hash=compute_datagen_identity_hash(
            "vector_search", {"options": {"dimensions": 128}}, backend=backend, backend_version="0.4.4"
        ),
    )
    report = ResultIntegrityValidator().validate(payload)
    assert next(c for c in report.checks if c.name == "sf1_row_counts").status == CheckStatus.FAIL


@pytest.mark.parametrize("version", [0.4, " 0.4.4 "])
def test_malformed_backend_version_cannot_establish_vector_counts(version) -> None:
    from benchbox.core.results.loader import reconstruct_benchmark_results

    payload = build_result_payload(_make_vector_search_result())
    payload["benchmark"].pop("dimensions")
    payload["benchmark"].update(data_generator_backend="benchbox-datagen", data_generator_backend_version=version)
    report = ResultIntegrityValidator().validate(payload)
    assert next(check for check in report.checks if check.name == "sf1_row_counts").status == CheckStatus.FAIL
    with pytest.raises(ValueError, match="backend_version"):
        reconstruct_benchmark_results(payload)


@pytest.mark.parametrize("name", [None, "Vector Search Benchmark"])
def test_vector_reconstruction_never_supplies_missing_scale(name):
    from benchbox.core.results.loader import reconstruct_benchmark_results

    payload = build_result_payload(_make_vector_search_result())
    del payload["benchmark"]["scale_factor"]
    if name is not None:
        del payload["benchmark"]["id"]
        payload["benchmark"]["name"] = name
    with pytest.raises(ValueError, match="scale_factor"):
        reconstruct_benchmark_results(payload)


@pytest.mark.parametrize("historical", [True, False])
def test_vector_identity_rejects_changed_generation_and_overflowing_scale(historical):
    from hashlib import sha256

    payload = build_result_payload(_make_vector_search_result())
    benchmark = payload["benchmark"]
    if historical:
        del benchmark["dimensions"]
        benchmark["data_generation_hash"] = sha256(b"datagen-v1").hexdigest()
    for change in ({"data_generation_version": 2}, {"scale_factor": 1e308}):
        report = ResultIntegrityValidator().validate({**payload, "benchmark": {**benchmark, **change}})
        assert next(c for c in report.checks if c.name == "sf1_row_counts").status == CheckStatus.FAIL


@pytest.mark.parametrize("as_list", [True, False])
@pytest.mark.parametrize("reverse", [True, False])
def test_duplicate_vector_counts_fail_independently_of_order(as_list, reverse):
    payload = build_result_payload(_make_vector_search_result())
    entries = [("VECTORS", {"rows": 1}), *payload["tables"].items()]
    if reverse:
        entries.reverse()
    payload["tables"] = [{"name": name, **info} for name, info in entries] if as_list else dict(entries)
    report = ResultIntegrityValidator().validate(payload)
    assert next(c for c in report.checks if c.name == "sf1_row_counts").status == CheckStatus.FAIL


def test_name_only_vector_reload_keeps_invalid_cardinality_visible():
    from benchbox.core.results.loader import reconstruct_benchmark_results

    payload = build_result_payload(_make_vector_search_result())
    del payload["benchmark"]["id"]
    payload["benchmark"]["name"] = "Vector Search Benchmark"
    payload["tables"]["vectors"]["rows"] = 1
    rebuilt = build_result_payload(reconstruct_benchmark_results(payload))
    assert rebuilt["benchmark"]["id"] == "vector_search"
    report = ResultIntegrityValidator().validate(rebuilt)
    assert next(c for c in report.checks if c.name == "sf1_row_counts").status == CheckStatus.FAIL


def test_vector_reconstruction_rejects_duplicate_even_if_it_has_no_statistics():
    from benchbox.core.results.loader import reconstruct_benchmark_results

    payload = build_result_payload(_make_vector_search_result())
    payload["tables"]["VECTORS"] = {}
    with pytest.raises(ValueError, match="Duplicate table"):
        reconstruct_benchmark_results(payload)


@pytest.mark.parametrize("seed", [99, None])
def test_vector_reconstruction_rejects_contradictory_seed(seed):
    from benchbox.core.results.loader import reconstruct_benchmark_results

    payload = build_result_payload(_make_vector_search_result())
    payload["benchmark"]["data_generation_seed"] = seed
    with pytest.raises(ValueError, match="data_generation_seed"):
        reconstruct_benchmark_results(payload)
    assert ResultIntegrityValidator().validate(payload).overall_status == CheckStatus.FAIL


def test_duplicate_json_counts_cannot_be_lost_during_validation_or_reload(tmp_path):
    from benchbox.core.results.loader import ResultLoadError, load_result_file

    payload = build_result_payload(_make_vector_search_result())
    path = tmp_path / "duplicated.json"
    path.write_text(json.dumps(payload).replace('"tables": {', '"tables": {"vectors": {"rows": 1},', 1))
    assert validate_file(path).overall_status == CheckStatus.FAIL
    assert validate_directory(tmp_path)[0].overall_status == CheckStatus.FAIL
    with pytest.raises(ResultLoadError, match="Duplicate result field: vectors"):
        load_result_file(path)


def test_vector_counts_preserve_identifier_spaces_and_allow_timing_only_auxiliary_tables():
    payload = build_result_payload(_make_vector_search_result())
    from benchbox.core.results.loader import reconstruct_benchmark_results

    payload["tables"]["extra"] = {"load_ms": 1}
    payload = build_result_payload(reconstruct_benchmark_results(payload))
    assert payload["tables"]["extra"] == {"load_ms": 1}
    validator = ResultIntegrityValidator()
    for status in (CheckStatus.PASS, CheckStatus.FAIL):
        report = validator.validate(payload)
        assert next(c for c in report.checks if c.name == "sf1_row_counts").status == status
        if status == CheckStatus.PASS:
            payload["tables"][" vectors "] = payload["tables"].pop("vectors")


def test_backend_whitespace_is_not_normalized_into_valid_vector_evidence():
    from benchbox.core.results.loader import reconstruct_benchmark_results

    payload = build_result_payload(_make_vector_search_result())
    payload["benchmark"]["data_generator_backend"] = " legacy "
    report = ResultIntegrityValidator().validate(payload)
    assert next(c for c in report.checks if c.name == "sf1_row_counts").status == CheckStatus.FAIL
    with pytest.raises(ValueError, match="data_generator_backend"):
        reconstruct_benchmark_results(payload)


@pytest.mark.parametrize("additional", [{"data_generator_backend_version": "0.4.4"}, {"vector_layout": None}])
def test_historical_legacy_identity_rejects_contradictory_metadata(additional):
    from hashlib import sha256

    payload = build_result_payload(_make_vector_search_result())
    payload["benchmark"].pop("dimensions")
    payload["benchmark"].update(data_generation_hash=sha256(b"datagen-v1").hexdigest(), **additional)
    report = ResultIntegrityValidator().validate(payload)
    assert next(c for c in report.checks if c.name == "sf1_row_counts").status == CheckStatus.FAIL


def test_historical_native_parquet_count_does_not_certify_width():
    from hashlib import sha256

    payload = build_result_payload(_make_vector_search_result())
    identity = {
        "base_constants_hash": sha256(b"datagen-v1benchmark-datagen-v2").hexdigest(),
        "configuration": None,
        "benchmark_datagen_version": 2,
        "data_generation_version": 1,
        "parquet_writer": "benchbox-datagen-0",
        "parquet_row_group_size": 122880,
        "generator_backend": "benchbox-datagen",
        "generator_backend_version": "0.4.2",
    }
    benchmark = payload["benchmark"]
    del benchmark["dimensions"]
    benchmark.update(
        data_generator_backend="benchbox-datagen",
        data_generator_backend_version="0.4.2",
        data_generation_hash=sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
    )
    report = ResultIntegrityValidator().validate(payload)
    assert next(c for c in report.checks if c.name == "sf1_row_counts").status == CheckStatus.PASS
    benchmark["dimensions"] = 1536
    report = ResultIntegrityValidator().validate(payload)
    assert next(c for c in report.checks if c.name == "sf1_row_counts").status == CheckStatus.FAIL


@pytest.mark.parametrize(
    "backend,width", [("legacy", 0), ("legacy", 1048577), ("native", 1048576), ("benchbox-datagen", 65537)]
)
def test_vector_width_is_checked_at_every_scale(backend, width) -> None:
    scale = 0.01
    from benchbox.core.results.loader import reconstruct_benchmark_results

    payload = build_result_payload(_make_vector_search_result())
    payload["benchmark"].update(scale_factor=scale, data_generator_backend=backend, dimensions=width)
    report = ResultIntegrityValidator().validate(payload)
    assert any(check.name == "vector_dimensions" and check.status == CheckStatus.FAIL for check in report.checks)
    with pytest.raises(ValueError, match="dimensions"):
        reconstruct_benchmark_results(payload)


@pytest.mark.parametrize("width", ["1536", True])
def test_vector_search_reconstruction_rejects_invalid_width(width) -> None:
    from benchbox.core.results.loader import reconstruct_benchmark_results

    payload = build_result_payload(_make_vector_search_result())
    payload["benchmark"]["dimensions"] = width
    with pytest.raises(ValueError, match="dimensions"):
        reconstruct_benchmark_results(payload)


def test_reused_database_cannot_publish_requested_vector_width() -> None:
    from types import SimpleNamespace

    from benchbox.core.runner.runner import _attach_datagen_version

    result = _make_vector_search_result()
    result.vector_dimensions = None
    _attach_datagen_version(result, SimpleNamespace(dimensions=65536), dataset_identity_established=False)
    payload = build_result_payload(result)
    assert "dimensions" not in payload["benchmark"]
    payload["version"] = payload.pop("result_schema_version", "2.7")
    payload["tables"]["vectors"] = {"rows": 1767}
    report = ResultIntegrityValidator().validate(payload)
    assert next(check for check in report.checks if check.name == "sf1_row_counts").status == CheckStatus.FAIL


@pytest.mark.parametrize("omit", [True, False])
def test_vector_search_sf1_requires_table_evidence(omit: bool) -> None:
    payload = build_result_payload(_make_vector_search_result())
    if omit:
        del payload["tables"]
    else:
        payload["tables"] = None
    report = ResultIntegrityValidator().validate(payload)
    check = next(check for check in report.checks if check.name == "sf1_row_counts")
    assert check.status == CheckStatus.FAIL
    assert "vectors" in check.details["missing"]


@pytest.mark.parametrize("identifier", ["vector-search", "vector search benchmark"])
def test_every_loader_vector_id_gets_vector_checks_before_and_after_reload(identifier):
    from benchbox.core.results.loader import reconstruct_benchmark_results

    payload = build_result_payload(_make_vector_search_result())
    payload["benchmark"]["id"] = identifier
    payload["tables"]["vectors"]["rows"] = 1
    for candidate in (payload, build_result_payload(reconstruct_benchmark_results(payload))):
        report = ResultIntegrityValidator().validate(candidate)
        assert report.benchmark_id == "vector_search"
        assert next(c for c in report.checks if c.name == "sf1_row_counts").status == CheckStatus.FAIL


def test_unknown_future_native_vector_version_is_not_verified() -> None:
    from benchbox.utils.datagen_version import compute_datagen_identity_hash

    payload = build_result_payload(_make_vector_search_result())
    benchmark = payload["benchmark"]
    benchmark.update(data_generator_backend="benchbox-datagen", data_generator_backend_version="999.0")
    benchmark["data_generation_hash"] = compute_datagen_identity_hash(
        "vector_search", {"options": {"dimensions": 128}}, backend="benchbox-datagen", backend_version="999.0"
    )
    payload["tables"]["vectors"]["rows"] = 1_000_000
    report = ResultIntegrityValidator().validate(payload)
    assert next(c for c in report.checks if c.name == "vector_dimensions").status == CheckStatus.FAIL


@pytest.mark.parametrize("release", ["0.4.7", "0.4.9"])
def test_adopted_releases_have_scale_evidence(release: str) -> None:
    from benchbox.utils.datagen_scale_evidence import RELEASE_SCALE_EVIDENCE, UNCHANGED_SOURCE_EVIDENCE

    assert RELEASE_SCALE_EVIDENCE[("tpch", release)] == frozenset({1.0, 10.0})
    assert RELEASE_SCALE_EVIDENCE[("tpcds", release)] == frozenset({0.009, 0.05, 0.25, 0.5, 10.0})
    assert set(UNCHANGED_SOURCE_EVIDENCE[("tpcds_obt", release)]) == {1.0, 10.0}
    assert set(UNCHANGED_SOURCE_EVIDENCE[("vector_search", release)]) == {None}


def test_unchanged_generator_source_carries_evidence_to_0_4_10() -> None:
    from benchbox.utils.datagen_scale_evidence import UNCHANGED_SOURCE_EVIDENCE

    assert set(UNCHANGED_SOURCE_EVIDENCE[("tpcds_obt", "0.4.10")]) == {1.0, 10.0}
    assert set(UNCHANGED_SOURCE_EVIDENCE[("vector_search", "0.4.10")]) == {None}


def test_a_release_that_was_never_adopted_has_no_scale_evidence() -> None:
    from benchbox.utils.datagen_scale_evidence import RELEASE_SCALE_EVIDENCE, UNCHANGED_SOURCE_EVIDENCE

    assert ("tpch", "0.4.8") not in RELEASE_SCALE_EVIDENCE
    assert ("vector_search", "0.4.8") not in UNCHANGED_SOURCE_EVIDENCE


@pytest.mark.parametrize(
    ("release", "scale", "evidence_class", "accepted"),
    [
        ("0.4.5", 0.01, "covered", True),
        ("0.4.5", 1.0, "unchanged_source", True),
        ("0.4.5", 10.0, "unchanged_source", True),
        ("0.4.5", 0.01, "release_evidence", False),
        ("0.4.5", 0.01, "unverified", False),
        ("0.4.5", 0.01, "made_up", False),
        ("0.4.5", 1.0, "covered", False),
        ("0.4.7", 1.0, "unchanged_source", True),
        ("0.4.7", 10.0, "unchanged_source", True),
        ("0.4.7", 1.0, "covered", False),
        ("0.4.8", 1.0, "unchanged_source", False),
        ("0.4.9", 1.0, "unchanged_source", True),
        ("0.4.10", 1.0, "unchanged_source", True),
    ],
)
def test_native_vector_bundle_evidence_class_must_match_its_scale_and_release(
    release, scale, evidence_class, accepted
) -> None:
    from benchbox.core.vector_search.generator import vector_count
    from benchbox.utils.datagen_contract import EVIDENCE_CLASS_FIELD
    from benchbox.utils.datagen_contract_registry import (
        BUNDLE_FIELD,
        ENTRIES_FIELD,
        PURPOSE_FRESHNESS,
        PURPOSE_INTEGRITY,
        current_entries,
    )
    from benchbox.utils.datagen_version import compute_datagen_identity_hash

    entries = current_entries("vector_search", PURPOSE_INTEGRITY)
    payload = build_result_payload(_make_vector_search_result())
    benchmark = payload["benchmark"]
    benchmark.update(
        data_generator_backend="benchbox-datagen", data_generator_backend_version=release, scale_factor=scale
    )
    benchmark[BUNDLE_FIELD] = {"entries": {PURPOSE_INTEGRITY: entries}, EVIDENCE_CLASS_FIELD: evidence_class}
    benchmark["data_generation_hash"] = compute_datagen_identity_hash(
        "vector_search",
        {"options": {"dimensions": 128}},
        backend="benchbox-datagen",
        backend_version=release,
        scale_factor=scale,
        output_stamp={ENTRIES_FIELD: {PURPOSE_FRESHNESS: entries}, EVIDENCE_CLASS_FIELD: evidence_class},
    )
    payload["tables"]["vectors"]["rows"] = vector_count(scale, 128)
    report = ResultIntegrityValidator().validate(payload)
    findings = [c.status for c in report.checks if c.name == "vector_dimensions"]
    assert findings == ([] if accepted else [CheckStatus.FAIL])


@pytest.mark.parametrize("encoding", ["list", "counts"])
def test_vector_reconstruction_accepts_every_table_encoding_integrity_accepts(encoding):
    from benchbox.core.results.loader import reconstruct_benchmark_results

    payload = build_result_payload(_make_vector_search_result())
    rows = {name: info["rows"] for name, info in payload["tables"].items() if "rows" in info}
    payload["tables"] = (
        [{"name": name, **info} for name, info in payload["tables"].items()] if encoding == "list" else rows
    )
    report = ResultIntegrityValidator().validate(payload)
    assert next(c for c in report.checks if c.name == "sf1_row_counts").status == CheckStatus.PASS
    result = reconstruct_benchmark_results(payload)
    assert {name: stats["rows"] for name, stats in result.table_statistics.items()} == rows


def _sf1_verdict(payload):
    report = ResultIntegrityValidator().validate(payload)
    check = next((c for c in report.checks if c.name == "sf1_row_counts"), None)
    return check.status if check else report.overall_status


@pytest.mark.parametrize("damage", ["duplicate", "bad_count", "unknown_encoding", "nameless"])
def test_tpch_reload_never_turns_a_failing_table_encoding_into_a_pass(damage):
    from benchbox.core.results.loader import reconstruct_benchmark_results

    payload = _make_valid_tpch_result()
    nation = next(table for table in payload["tables"] if table["name"] == "nation")
    if damage == "duplicate":
        payload["tables"].append({"name": "NATION", "rows": 1})
    elif damage == "bad_count":
        nation["rows"] = "25"
    elif damage == "unknown_encoding":
        payload["tables"] = "nation"
    else:
        payload["tables"].append({"rows": 1})
    raw_status = _sf1_verdict(payload)
    try:
        rebuilt = build_result_payload(reconstruct_benchmark_results(payload))
    except ValueError:
        return
    assert _sf1_verdict(rebuilt) == raw_status


def test_tpch_list_encoded_tables_round_trip_with_the_same_verdict():
    from benchbox.core.results.loader import reconstruct_benchmark_results

    payload = _make_valid_tpch_result()
    rebuilt = build_result_payload(reconstruct_benchmark_results(payload))
    assert _sf1_verdict(rebuilt) == _sf1_verdict(payload) == CheckStatus.PASS


_SECTION_SHAPES = {
    **dict.fromkeys(
        ("run", "benchmark", "platform", "config", "summary", "phases", "execution", "environment", "export"),
        [None, [], "x", 1],
    ),
    "queries": [None, {}, "x", 1],
    "tables": ["x", 1],
}


def test_directory_scan_survives_any_malformed_section(tmp_path):
    inventory = {"schema_version": "1", "bundles": []}
    cases = {
        f"{section}_{index}": (section, bad)
        for section, shapes in _SECTION_SHAPES.items()
        for index, bad in enumerate(shapes)
    }
    for name, (section, bad) in cases.items():
        (tmp_path / f"a_{name}.json").write_text(json.dumps({**inventory, section: bad}))
    (tmp_path / "z_valid.json").write_text(json.dumps(_make_valid_tpch_result()))
    reports = {Path(r.file).stem: r.overall_status for r in validate_directory(tmp_path)}
    assert reports["z_valid"] == CheckStatus.PASS
    assert all(reports.get(f"a_{name}", CheckStatus.FAIL) == CheckStatus.FAIL for name in cases)


@pytest.mark.parametrize("nested", [("summary", "queries"), ("summary", "timing"), ("run", "id")])
def test_directory_scan_survives_malformed_nested_values(tmp_path, nested):
    data = _make_valid_tpch_result()
    data[nested[0]][nested[1]] = None
    (tmp_path / "a_bad.json").write_text(json.dumps(data))
    (tmp_path / "b_valid.json").write_text(json.dumps(_make_valid_tpch_result()))
    reports = {Path(r.file).stem: r.overall_status for r in validate_directory(tmp_path)}
    assert reports["b_valid"] == CheckStatus.PASS
    assert "a_bad" in reports


_BASE_ERA_IDENTITIES = {
    ("legacy", 128): "e80f86609b28f54604180323b48ec5b16d104c82173ab5626729dbd851ecad3f",
    ("legacy", 1536): "c1f0af59a652ee1c2a2298ebf0032f9e240e0a93ff489026a78626435cf11053",
    ("native", 128): "1d136ef4029597c225f724d6adae9e2f0fbf66136a3408aef35313439e0270c8",
    ("native", 1536): "ba9fa4378dd4211fc3c8a372ce7f512ac040fa72bc06c7dfd960c85e5550eb84",
}


def _base_era_payload(backend: str, width: int, vectors: int) -> dict[str, Any]:
    payload = build_result_payload(_make_vector_search_result())
    benchmark = payload["benchmark"]
    benchmark.pop("dimensions", None)
    benchmark.pop("vector_layout", None)
    benchmark["data_generation_hash"] = _BASE_ERA_IDENTITIES[(backend, width)]
    if backend == "native":
        benchmark.update(data_generator_backend="benchbox-datagen", data_generator_backend_version="0.4.2")
    payload["tables"]["vectors"]["rows"] = vectors
    return payload


@pytest.mark.parametrize(
    ("backend", "width", "vectors", "count_status"),
    [
        ("legacy", 1536, 1_000_000, CheckStatus.PASS),
        ("native", 128, 1_000_000, CheckStatus.PASS),
        ("native", 1536, 81_270, CheckStatus.FAIL),
    ],
)
def test_earlier_width_hashed_identity_is_unverified_but_keeps_the_fixed_count(backend, width, vectors, count_status):
    report = ResultIntegrityValidator().validate(_base_era_payload(backend, width, vectors))
    checks = {check.name: check.status for check in report.checks}
    assert checks["vector_dimensions"] == CheckStatus.WARN
    assert checks["sf1_row_counts"] == count_status


def test_width_hashed_native_043_does_not_use_the_fixed_count():
    payload = _base_era_payload("native", 1536, 83_333)
    payload["benchmark"].update(
        data_generator_backend_version="0.4.3",
        data_generation_hash="035f7afcd4c50017287f9bdbb4932698182aa77b03812a47247d37b85f2f1306",
    )
    report = ResultIntegrityValidator().validate(payload)
    assert next(check for check in report.checks if check.name == "sf1_row_counts").status == CheckStatus.WARN


@pytest.mark.parametrize("version", ["0.4.1", "0.0.1"])
def test_earlier_native_identity_with_another_version_is_not_recognised(version):
    payload = _base_era_payload("native", 128, 1_000_000)
    payload["benchmark"]["data_generator_backend_version"] = version
    report = ResultIntegrityValidator().validate(payload)
    assert next(c for c in report.checks if c.name == "vector_dimensions").status == CheckStatus.FAIL


def test_unreleased_native_versions_build_no_digest_sets():
    from benchbox.core.results import integrity_validator

    integrity_validator._base_era_digests.cache_clear()
    for version in ("0.0.1", "0.0.2", "0.1.dev7"):
        payload = _base_era_payload("native", 128, 1_000_000)
        payload["benchmark"]["data_generator_backend_version"] = version
        ResultIntegrityValidator().validate(payload)
    assert integrity_validator._base_era_digests.cache_info().currsize == 0


def test_missing_datagen_library_leaves_vector_counts_unverified_and_the_scan_continues(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "benchbox_datagen", None)
    (tmp_path / "a_vector.json").write_text(json.dumps(build_result_payload(_make_vector_search_result())))
    (tmp_path / "b_tpch.json").write_text(json.dumps(_make_valid_tpch_result()))
    reports = {Path(r.file).stem: r for r in validate_directory(tmp_path)}
    count = next(c for c in reports["a_vector"].checks if c.name == "sf1_row_counts")
    assert count.status == CheckStatus.WARN
    assert "benchbox-datagen" in count.message
    assert reports["b_tpch"].overall_status == CheckStatus.PASS


@pytest.mark.parametrize(("queries", "expected"), [(100, CheckStatus.WARN), (99, CheckStatus.FAIL)])
def test_unavailable_datagen_library_leaves_vectors_unverified_but_still_checks_other_tables(
    monkeypatch, queries, expected
):
    monkeypatch.setitem(sys.modules, "benchbox_datagen", None)
    payload = build_result_payload(_make_vector_search_result())
    payload["tables"]["vector_queries"]["rows"] = queries
    report = ResultIntegrityValidator().validate(payload)
    assert next(c for c in report.checks if c.name == "sf1_row_counts").status == expected
