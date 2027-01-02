from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import benchbox.validation.bundle as bundle_module
from benchbox.core.results.platform_timing import (
    StatementTiming,
    build_platform_timing,
    unavailable_platform_timing,
)
from benchbox.core.results.timer_scope import RecordedRequest
from benchbox.core.results.timing_fields import PLATFORM_TIMING_STATUSES, THROUGHPUT_LOOKUP_SKIPPED
from benchbox.core.validation.stream_checks import reference_for, stream_checks_record
from benchbox.platforms.base.timing_contract import TimingContractMixin
from benchbox.validation.bundle import (
    KNOWN_DEFECT_IDS,
    KNOWN_DEFECT_REASON_MAX_LEN,
    KNOWN_DEFECT_REASONS,
    SUBMISSION_NOTES_MAX_LEN,
    ValidationResult,
    _validate_execution_consistency,
    _validate_manifest_hash,
    _validate_manifest_provenance,
    discover_bundles,
    format_pr_comment,
    format_summary,
    known_defect_reason,
    validate_bundles,
)
from scripts.validate_submission import main

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


ATTESTATION = {"cpu_model": "Apple M4", "cpu_identity_provenance": "user_attested", "attested_by": "maintainer"}


def _with_measurement_row_count_evidence(data: dict) -> dict:
    summary = data.get("summary")
    queries = data.get("queries")
    if not isinstance(summary, dict) or summary.get("validation") != "passed" or not isinstance(queries, list):
        return data
    measurements = [q for q in queries if isinstance(q, dict) and q.get("run_type", "measurement") == "measurement"]
    if not measurements or any("row_count_validation" in q for q in measurements):
        return data
    for query in measurements:
        rows = query.get("rows")
        query.update(_passed_row_count(rows) if isinstance(rows, int) else _passed_row_count())
    return data


def _validate_bundle(data: dict, vr: ValidationResult, **flags) -> None:
    evidenced = data if flags.get("allow_partial_validation") else _with_measurement_row_count_evidence(data)
    bundle_module._validate_bundle(evidenced, vr, **flags)


class TestManifestProvenance:
    def _run(self, manifest: dict, bundle_name: str = "tpch_result.json", subdir: str = "bundles") -> ValidationResult:
        vr = ValidationResult("test")
        primary_path = Path("/repo") / "results-data" / subdir / bundle_name
        _validate_manifest_provenance(manifest, primary_path, vr)
        return vr

    def test_absent_provenance_fields_ok(self):
        assert self._run({"bundle_file": "x", "bundle_hash": "y"}).ok

    def test_valid_funding_ok(self):
        assert self._run({"funding": "employer"}).ok

    def test_free_trial_funding_needs_vendor_permission(self):
        assert not self._run({"funding": "free-trial"}).ok
        assert self._run({"funding": "free-trial", "vendor_permission": "approval 2026-11-01"}).ok

    def test_invalid_funding_rejected(self):
        vr = self._run({"funding": "crowdfunded"})
        assert not vr.ok
        assert any("funding" in e for e in vr.errors)

    def test_free_tier_without_permission_rejected(self):
        vr = self._run({"platform": "databricks", "plan_tier": "free"})
        assert not vr.ok
        assert any("written permission" in e for e in vr.errors)

    @pytest.mark.parametrize("build", ["release", "development"])
    def test_preview_with_permission_needs_a_released_build_recorded_in_the_bundle(self, tmp_path, build):
        bundle = tmp_path / "results-data" / "bundles" / "tpch_result.json"
        bundle.parent.mkdir(parents=True)
        bundle.write_text(
            json.dumps({"platform": {"name": "Snowflake"}, "execution": {"benchbox_build": build}}), encoding="utf-8"
        )
        vr = ValidationResult("test")
        _validate_manifest_provenance(
            {
                "plan_tier": "paid",
                "preview_features": ["hybrid tables"],
                "vendor_permission": "approval 2026-11-01",
                "vendor_notice": {"sent_on": "2026-11-01", "reference": "ticket"},
                "self_run": True,
                "bundle_benchbox_build": "release",
            },
            bundle,
            vr,
        )
        assert vr.ok == (build == "release")
        assert vr.warnings == []

    def test_contradictory_schema_versions_are_refused_instead_of_raising(self, tmp_path):
        bundle = tmp_path / "results-data" / "bundles" / "tpch_result.json"
        bundle.parent.mkdir(parents=True)
        bundle.write_text(
            json.dumps({"platform": {"name": "BigQuery"}, "result_schema_version": "2.14", "version": "2.17"}),
            encoding="utf-8",
        )
        vr = ValidationResult("test")
        _validate_manifest_provenance({"plan_tier": "paid", "self_run": True, "released_build": True}, bundle, vr)
        assert any("released BenchBox version" in error for error in vr.errors)

    def test_mandatory_platform_without_fields_refused_after_cutoff(self):
        vr = self._run({"platform": "snowflake", "submitted_at": "2026-11-18T00:00:00+00:00"})
        assert not vr.ok
        assert any("vendor_notice" in e for e in vr.errors)

    def test_old_bundle_run_date_does_not_excuse_missing_vendor_fields(self, tmp_path):
        bundle = tmp_path / "results-data" / "bundles" / "tpch_result.json"
        bundle.parent.mkdir(parents=True)
        bundle.write_text(
            json.dumps({"platform": {"name": "Snowflake"}, "run": {"timestamp": "2026-09-19T21:11:34.793439"}}),
            encoding="utf-8",
        )
        vr = ValidationResult("test")
        _validate_manifest_provenance({"funding": "unspecified", "result_source": "internal"}, bundle, vr)
        assert not vr.ok
        assert any("plan_tier" in e for e in vr.errors)

    def test_manifest_cannot_supply_its_own_bundle_run_date(self, tmp_path):
        bundle = tmp_path / "results-data" / "bundles" / "tpch_result.json"
        bundle.parent.mkdir(parents=True)
        bundle.write_text(json.dumps({"platform": {"name": "Snowflake"}}), encoding="utf-8")
        vr = ValidationResult("test")
        _validate_manifest_provenance(
            {"bundle_run_timestamp": "2026-01-01T00:00:00", "result_source": "internal"}, bundle, vr
        )
        assert not vr.ok

    def test_bundle_platform_and_funding_override_manifest(self, tmp_path):
        bundle = tmp_path / "results-data" / "bundles" / "tpch_result.json"
        bundle.parent.mkdir(parents=True)
        bundle.write_text(
            json.dumps({"platform": {"name": "Databricks"}, "provenance": {"funding": "free-trial"}}),
            encoding="utf-8",
        )
        vr = ValidationResult("test")
        _validate_manifest_provenance({"platform": "duckdb", "funding": "employer"}, bundle, vr)

        assert not vr.ok
        assert any("written permission" in e and "Databricks" in e for e in vr.errors)

    def test_notes_too_long_rejected(self):
        vr = self._run({"submission_notes": "x" * (SUBMISSION_NOTES_MAX_LEN + 1)})
        assert not vr.ok
        assert any("submission_notes" in e for e in vr.errors)

    def test_notes_non_string_rejected(self):
        vr = self._run({"submission_notes": 123})
        assert not vr.ok

    def test_notes_at_limit_ok(self):
        assert self._run({"submission_notes": "x" * SUBMISSION_NOTES_MAX_LEN}).ok

    def test_community_source_ok(self):
        assert self._run({"result_source": "community"}).ok

    def test_internal_source_ok(self):
        assert self._run({"result_source": "internal"}).ok

    def test_invalid_source_rejected(self):
        vr = self._run({"result_source": "partner"})
        assert not vr.ok
        assert any("result_source" in e for e in vr.errors)

    def test_self_asserted_vendor_outside_vendor_subtree_rejected(self):
        vr = self._run({"result_source": "vendor"}, subdir="bundles")
        assert not vr.ok
        assert any("vendor" in e and "self-assert" in e for e in vr.errors)

    def test_vendor_allowed_under_vendor_subtree(self):
        vr = self._run({"result_source": "vendor"}, subdir="bundles/vendor")
        assert vr.ok

    def test_absent_known_defects_ok(self):
        assert self._run({}).ok

    def test_valid_known_defects_ok(self):
        assert self._run({"known_defects": ["defective-macdbgen-addresses"]}).ok

    def test_tpcds_obt_parameter_defect_ok(self):
        assert self._run({"known_defects": ["defective-tpcds-obt-parameters"]}).ok

    def test_superseded_sql_translation_defect_ok(self):
        assert self._run({"known_defects": ["defective-superseded-sql-translation"]}).ok

    def test_variant_or_loader_wrong_result_defect_ok(self):
        assert self._run({"known_defects": ["defective-variant-or-loader-wrong-result"]}).ok

    def test_known_defect_reason_ok(self):
        assert self._run(
            {"known_defects": ["defective-variant-or-loader-wrong-result"], "known_defect_reason": "Old scale."}
        ).ok

    @pytest.mark.parametrize("reason", ["", "   ", 5, "x" * (KNOWN_DEFECT_REASON_MAX_LEN + 1)])
    def test_invalid_known_defect_reason_rejected(self, reason):
        vr = self._run({"known_defects": ["defective-variant-or-loader-wrong-result"], "known_defect_reason": reason})
        assert not vr.ok
        assert any("known_defect_reason" in e for e in vr.errors)

    def test_known_defect_reason_without_known_defects_rejected(self):
        vr = self._run({"known_defect_reason": "Old scale."})
        assert not vr.ok
        assert any("requires known_defects" in e for e in vr.errors)

    def test_every_known_defect_id_has_a_default_reason(self):
        assert set(KNOWN_DEFECT_REASONS) == set(KNOWN_DEFECT_IDS)
        assert all(0 < len(reason) <= KNOWN_DEFECT_REASON_MAX_LEN for reason in KNOWN_DEFECT_REASONS.values())

    def test_known_defect_reason_prefers_the_recorded_text(self):
        payload = {"known_defects": ["defective-macdbgen-addresses"], "known_defect_reason": " Custom reason. "}
        assert known_defect_reason(payload) == "Custom reason."

    def test_known_defect_reason_falls_back_to_the_id_text(self):
        payload = {"known_defects": ["defective-macdbgen-addresses", "defective-windows-dsdgen-scale"]}
        reason = known_defect_reason(payload)
        assert KNOWN_DEFECT_REASONS["defective-macdbgen-addresses"] in reason
        assert KNOWN_DEFECT_REASONS["defective-windows-dsdgen-scale"] in reason

    def test_known_defect_reason_is_absent_without_a_known_defect(self):
        assert known_defect_reason({"known_defect_reason": "Old scale."}) is None
        assert known_defect_reason({"known_defects": ["future-defect"]}) is None

    def test_cpu_attestation_ok(self, tmp_path):
        primary = tmp_path / "bundle.json"
        primary.write_text(json.dumps({"environment": {"os": "Darwin 25.0"}}), encoding="utf-8")
        vr = ValidationResult("test")
        _validate_manifest_provenance({"result_source": "internal", "cpu_attestation": ATTESTATION}, primary, vr)
        assert vr.ok

    @pytest.mark.parametrize(
        "attestation",
        [
            "Apple M4",
            {"cpu_model": "Apple M4"},
            {"cpu_model": "Apple M4", "cpu_identity_provenance": "user_attested", "unknown": "x"},
        ],
    )
    def test_invalid_cpu_attestation_rejected(self, attestation):
        vr = self._run({"cpu_attestation": attestation})
        assert not vr.ok
        assert any("cpu_attestation" in e for e in vr.errors)

    @pytest.mark.parametrize(
        "attestation",
        [
            {**ATTESTATION, "cpu_model": ""},
            {**ATTESTATION, "cpu_identity_provenance": "measured"},
        ],
    )
    def test_incomplete_maintainer_cpu_attestation_rejected(self, attestation):
        vr = self._run({"result_source": "internal", "cpu_attestation": attestation})
        assert any("needs a non-empty cpu_model" in e for e in vr.errors)

    def test_cpu_attestation_needs_the_maintainer_on_an_internal_source(self, tmp_path):
        primary = tmp_path / "bundle.json"
        primary.write_text(json.dumps({"environment": {}}), encoding="utf-8")
        for manifest in (
            {"result_source": "community", "cpu_attestation": ATTESTATION},
            {"result_source": "internal", "cpu_attestation": {**ATTESTATION, "attested_by": "submitter"}},
        ):
            vr = ValidationResult("test")
            _validate_manifest_provenance(manifest, primary, vr)
            assert any("only from the maintainer" in e for e in vr.errors)

    def test_cpu_attestation_is_refused_for_a_client_host_cpu(self, tmp_path):
        primary = tmp_path / "bundle.json"
        primary.write_text(json.dumps({"environment": {"client_host": {"cpu_model": "AMD EPYC"}}}), encoding="utf-8")
        vr = ValidationResult("test")
        _validate_manifest_provenance({"result_source": "internal", "cpu_attestation": ATTESTATION}, primary, vr)
        assert any("records no cpu_model" in e for e in vr.errors)

    def test_cpu_attestation_is_refused_for_a_bundle_that_records_a_cpu(self, tmp_path):
        primary = tmp_path / "bundle.json"
        primary.write_text(json.dumps({"environment": {"cpu_model": "AMD EPYC 7763"}}), encoding="utf-8")
        vr = ValidationResult("test")
        _validate_manifest_provenance({"result_source": "internal", "cpu_attestation": ATTESTATION}, primary, vr)
        assert not vr.ok
        assert any("records no cpu_model" in e for e in vr.errors)

    def test_sqlite_clickbench_row_count_defect_ok(self):
        assert self._run({"known_defects": ["defective-sqlite-clickbench-row-counts"]}).ok

    def test_multiple_known_defects_ok(self):
        assert self._run({"known_defects": ["defective-macdbgen-addresses", "defective-windows-dsdgen-scale"]}).ok

    def test_unknown_known_defect_rejected(self):
        vr = self._run({"known_defects": ["defective-everything"]})
        assert not vr.ok
        assert any("known_defects" in e for e in vr.errors)

    def test_non_list_known_defects_rejected(self):
        vr = self._run({"known_defects": "defective-macdbgen-addresses"})
        assert not vr.ok
        assert any("known_defects" in e for e in vr.errors)

    def test_empty_known_defects_rejected(self):
        vr = self._run({"known_defects": []})
        assert not vr.ok
        assert any("known_defects" in e for e in vr.errors)

    def test_non_string_known_defect_member_rejected(self):
        vr = self._run({"known_defects": ["defective-macdbgen-addresses", 7]})
        assert not vr.ok
        assert any("known_defects" in e for e in vr.errors)

    def test_execution_class_attestation_with_evidence_ok(self):
        assert self._run(
            {
                "execution_class": "container",
                "container_host_os": "macOS",
                "execution_class_evidence": "Linux kernel on Apple CPU vendor",
            }
        ).ok

    def test_execution_class_attestation_requires_evidence(self):
        vr = self._run({"execution_class": "container"})
        assert not vr.ok
        assert any("execution_class_evidence" in e for e in vr.errors)

    @pytest.mark.parametrize(
        "fields",
        [
            {"execution_class": "vm", "execution_class_evidence": "x"},
            {"execution_class": "container", "execution_class_evidence": "x", "container_runtime": ""},
            {"execution_class": "native", "execution_class_evidence": "x", "container_host_os": "macOS"},
        ],
    )
    def test_invalid_execution_class_attestation_rejected(self, fields):
        assert not self._run(fields).ok


def _passed_row_count(rows: int = 5) -> dict:
    return {"rows": rows, "row_count_validation": {"status": "PASSED", "expected": rows, "actual": rows}}


def _minimal_bundle() -> dict:
    return {
        "version": "2.2",
        "run": {
            "id": "abc123",
            "timestamp": "2026-04-01T12:00:00",
            "total_duration_ms": 5000,
        },
        "benchmark": {
            "id": "tpch",
            "name": "TPC-H",
            "scale_factor": 1.0,
        },
        "platform": {
            "name": "DuckDB",
            "version": "1.4.3",
        },
        "summary": {
            "validation": "passed",
            "queries": {"total": 22, "passed": 22, "failed": 0},
        },
        "phases": {"validation": {"status": "PASSED"}, "power_test": {"status": "COMPLETED"}},
        "queries": [
            {
                "id": f"Q{i}",
                "ms": 100 + i * 10,
                "status": "SUCCESS",
                **_passed_row_count(),
            }
            for i in range(1, 23)
        ],
    }


def _load_validate_corpus():
    import importlib.util
    import sys

    path = Path(__file__).resolve().parents[3] / "results-data" / "validate_corpus.py"
    spec = importlib.util.spec_from_file_location("validate_corpus_submission_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _obt_exact_bundle(*workloads: tuple[str, int, int, int | None]) -> dict:
    reference = reference_for("tpcds_obt", 1.0)
    assert reference is not None
    native_version = reference.provenance["generator"]["query_generation"]["native_generator_version"]
    data = _minimal_bundle()
    data["version"] = "2.7"
    data["benchmark"].update(id="tpcds_obt", data_generation_hash=reference.data_stamp)
    data["config"] = {
        "query_generator": {
            "backend": "native",
            "name": "benchbox-datagen",
            "version": native_version,
            "output_contract_entries": reference.provenance["generator"]["query_generation"]["output_contract_entries"],
            "wrapped_queries": [],
        }
    }
    power_seeds = [seed for phase, _, _, seed in workloads if phase == "power" and seed is not None]
    if power_seeds:
        data["config"]["seed"] = power_seeds[0]
    data["run"].update(
        timing_method=1, net_estimate_status="timing_method", iterations=max(row[1] for row in workloads)
    )
    data["tables"] = {"tpcds_sales_returns_obt": {"rows": 8_000_000}}
    queries = []
    for phase, iteration, stream, seed in workloads:
        draw = reference.exact_stream(seed, None)
        assert draw is not None
        for index, (statement, count) in enumerate(draw.row_counts.items()):
            row = _passed_row_count(count)
            row["row_count_validation"].update(check="exact", bound=f"exactly {count}", seed=seed, streams_index=None)
            queries.append(
                {
                    **row,
                    "id": statement,
                    "ms": 100 + index,
                    "status": "SUCCESS",
                    "run_type": "measurement",
                    "test_type": phase,
                    "iter": iteration,
                    "stream": stream,
                }
            )
    data["queries"] = queries
    data["validation"] = {"stream_checks": stream_checks_record("tpcds_obt", 1.0, queries)}
    data["phases"]["power_test"]["duration_ms"] = 20_000
    data["summary"]["queries"].update(total=len(queries), passed=len(queries))
    streams = {stream for phase, _, stream, _ in workloads if phase == "throughput"}
    if streams:
        data["config"]["streams"] = len(streams)
        data["phases"]["throughput_test"] = {
            "status": "COMPLETED",
            "duration_ms": 25_000,
            "stream_results": [{"stream_id": stream, "success": True} for stream in sorted(streams)],
        }
    return data


class TestOBTExactSubmission:
    def test_stale_generator_cannot_certify_a_matching_receipt(self, monkeypatch):
        from benchbox.core.tpcds import c_tools

        data = _obt_exact_bundle(("power", 1, 0, None))
        monkeypatch.setattr(c_tools, "SUBSCALE_TEMPLATE_OVERRIDES", {})
        assert any("current query generation" in error for error in bundle_module.obt_eligibility_errors(data))

    @pytest.mark.parametrize("phase", ["power_test", "throughput_test"])
    def test_missing_phase_duration_cannot_certify_completed_work(self, phase):
        data = _obt_exact_bundle(("power", 1, 0, None), ("throughput", 1, 1, 1001))
        del data["phases"][phase]["duration_ms"]
        assert any(f"{phase}.duration_ms" in error for error in bundle_module.obt_eligibility_errors(data))

    def test_phase_shorter_than_its_longest_stream_is_rejected(self):
        data = _obt_exact_bundle(("power", 1, 0, None), ("throughput", 1, 1, 1001))
        data["phases"]["throughput_test"]["duration_ms"] = 1
        assert any("shorter than" in error for error in bundle_module.obt_eligibility_errors(data))

    def test_warmup_row_error_invalidates_publication_and_ranking(self):
        data = _obt_exact_bundle(("power", 1, 0, None))
        row = data["queries"][0]
        evidence = {**row["row_count_validation"], "status": "ERROR"}
        data["queries"].append({**row, "run_type": "warmup", "row_count_validation": evidence})
        for retained in (False, True):
            errors = bundle_module.obt_eligibility_errors(data, allow_retained=retained)
            assert any("contradicts the recorded row-count evidence" in error for error in errors)

    def test_requested_phases_and_stream_count_must_match_evidence(self):
        from benchbox.validation.bundle import obt_eligibility_errors

        data = _obt_exact_bundle(("power", 1, 0, 1001), ("throughput", 1, 1, 1001), ("throughput", 1, 2, 1002))
        data["phases"]["power_test"]["status"] = "completed"
        data["phases"]["throughput_test"]["status"] = "completed"
        assert not obt_eligibility_errors(data)
        del data["config"]["streams"]
        assert any("config.streams" in error for error in obt_eligibility_errors(data))
        data["phases"]["validation"]["status"] = "FAILED"
        assert any("contradicts phases.validation" in error for error in obt_eligibility_errors(data))
        data["config"].update(phases=["maintenance"], streams=3)
        data["run"]["streams"] = 2
        errors = obt_eligibility_errors(data)
        assert any("requested maintenance" in error for error in errors)
        assert any("declares 3 streams but records 2" in error for error in errors)

    def test_obt_counts_and_scoring_filters_are_strict(self):
        from benchbox.validation.bundle import obt_eligibility_errors

        data = _obt_exact_bundle(("power", 1, 0, None))
        row = next(query for query in data["queries"] if query["rows"] == 1)
        row["run_type"] = "MEASUREMENT"
        assert any("run_type" in error for error in obt_eligibility_errors(data))
        row["run_type"] = "measurement"
        row["rows"] = True
        row["row_count_validation"].update(expected=True, actual=True)
        assert any("must return 1 rows" in error for error in obt_eligibility_errors(data))

    @pytest.mark.parametrize(
        "workloads",
        [
            (("power", 1, 0, None),),
            (("power", 1, 1, None), ("power", 2, 2, None)),
            (("power", 1, 0, None), ("throughput", 1, 1, 1001), ("throughput", 1, 2, 1002)),
        ],
    )
    def test_complete_workloads_pass(self, workloads):
        vr = ValidationResult("obt")
        _validate_bundle(_obt_exact_bundle(*workloads), vr)
        assert vr.ok, vr.errors

    @pytest.mark.parametrize("allow_partial_validation", [False, True])
    def test_matching_reported_counts_do_not_override_exact_draw(self, allow_partial_validation):
        data = _obt_exact_bundle(("power", 1, 1, 1001))
        row = data["queries"][1]
        count = row["rows"] + 1
        row["rows"] = count
        row["row_count_validation"].update(actual=count, expected=count, bound=f"exactly {count}")
        vr = ValidationResult("obt")
        _validate_bundle(data, vr, allow_partial_validation=allow_partial_validation)
        assert any("must return" in error and "for draw (1001, None)" in error for error in vr.errors)

    @pytest.mark.parametrize("allow_partial_validation", [False, True])
    def test_matching_reported_layouts_do_not_override_reference(self, allow_partial_validation):
        data = _obt_exact_bundle(("power", 1, 1, None))
        forged = "a" * 64
        data["benchmark"]["data_generation_hash"] = forged
        data["validation"]["stream_checks"]["references"][0]["data_stamp"] = forged
        vr = ValidationResult("obt")
        _validate_bundle(data, vr, allow_partial_validation=allow_partial_validation)
        assert any("must match the shipped row-count reference" in error for error in vr.errors)

    def test_unshipped_draw_is_not_exact_evidence(self):
        data = _obt_exact_bundle(("power", 1, 1, None))
        for row in data["queries"]:
            row["row_count_validation"]["streams_index"] = 1
        vr = ValidationResult("obt")
        _validate_bundle(data, vr)
        assert any("unknown TPC-DS OBT reference draw" in error for error in vr.errors)

    @pytest.mark.parametrize(
        ("mutation", "error_fragment"),
        [("missing", "covers 92 of 93"), ("duplicate", "duplicates TPC-DS OBT"), ("extra", "unexpected TPC-DS OBT")],
    )
    def test_workloads_reject_missing_duplicate_and_extra_statements(self, mutation, error_fragment):
        data = _obt_exact_bundle(("power", 1, 1, None), ("power", 2, 2, None))
        queries = data["queries"]
        if mutation == "missing":
            queries.pop()
        else:
            row = queries[-1].copy()
            if mutation == "extra":
                row["id"] = "8"
            queries.append(row)
        vr = ValidationResult("obt")
        _validate_bundle(data, vr)
        assert any(error_fragment in error for error in vr.errors), vr.errors

    def test_retained_no_reference_requires_an_exact_archive_in_partial_mode(self):
        corpus = Path(__file__).resolve().parents[3] / "results-data" / "bundles"
        retained = []
        for path in corpus.glob("tpcds_obt_*.json"):
            if not bundle_module.is_primary_bundle_file(path):
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
            if bundle_module._corpus_rule.retained_obt_no_reference(data):
                retained.append(data)
        assert len(retained) == len(bundle_module._corpus_rule.RETAINED_OBT_NO_REFERENCE_DIGESTS)
        for data in retained:
            trusted = ValidationResult("archive")
            _validate_bundle(data, trusted, allow_partial_validation=True)
            assert trusted.ok, trusted.errors
            strict = ValidationResult("archive")
            _validate_bundle(data, strict)
            assert not strict.ok
        data = retained[0]
        data["run"]["id"] += "-modified"
        trusted = ValidationResult("modified archive")
        _validate_bundle(data, trusted, allow_partial_validation=True)
        assert not trusted.ok

    @pytest.mark.parametrize(
        "mutator",
        [
            lambda d: d.pop("config"),
            lambda d: d["config"].pop("query_generator"),
            lambda d: d["config"]["query_generator"].update(
                output_contract_entries={"query_generation": {"x": "0" * 64}}
            ),
            lambda d: d["config"].update(seed=1001),
        ],
    )
    def test_rejects_missing_or_mismatched_query_generator_and_draw_seed(self, mutator):
        data = _obt_exact_bundle(("power", 1, 0, None))
        mutator(data)
        vr = ValidationResult("obt")
        _validate_bundle(data, vr)
        assert not vr.ok

    @pytest.mark.parametrize("stream,seed", [(1, 1002), (2, 1001)])
    def test_rejects_substitution_of_another_streams_complete_draw(self, stream, seed):
        data = _obt_exact_bundle(("power", 1, 0, None), ("throughput", 1, 1, 1001), ("throughput", 1, 2, 1002))
        other = _obt_exact_bundle(("throughput", 1, stream, seed))
        data["queries"] = [q for q in data["queries"] if q["stream"] != stream] + other["queries"]
        errors = bundle_module.obt_eligibility_errors(data)
        assert any("does not match executed workload" in error for error in errors)

    def test_rejects_undeclared_complete_stream(self):
        data = _obt_exact_bundle(("power", 1, 0, None), ("throughput", 1, 1, 1001), ("throughput", 1, 2, 1002))
        data["phases"]["throughput_test"]["stream_results"].pop()
        assert any("Undeclared" in error for error in bundle_module.obt_eligibility_errors(data))

    @pytest.mark.parametrize("block", [None, {"status": "FAILED"}, {"status": "NOT_RUN"}])
    @pytest.mark.parametrize("declaration", ["combined", "phases"])
    def test_requested_throughput_requires_a_completed_block(self, block, declaration):
        data = _obt_exact_bundle(("power", 1, 0, None))
        if declaration == "combined":
            data["benchmark"]["test_type"] = "combined"
        else:
            data["config"]["phases"] = ["power", "throughput"]
        if block:
            data["phases"]["throughput_test"] = block
        assert any("phases.throughput_test" in error for error in bundle_module.obt_eligibility_errors(data))

    @pytest.mark.parametrize("count", [None, 3])
    def test_prefix_does_not_prove_complete_iterations(self, count):
        data = _obt_exact_bundle(("power", 1, 1, None), ("power", 2, 2, None))
        if count is None:
            data["run"].pop("iterations")
        else:
            data["run"]["iterations"] = count
        assert any("iterations" in error for error in bundle_module.obt_eligibility_errors(data))

    @pytest.mark.parametrize("check", [[], {}])
    def test_malformed_check_is_an_eligibility_error(self, check):
        data = _obt_exact_bundle(("power", 1, 0, None))
        data["queries"][0]["row_count_validation"]["check"] = check
        assert any("requires exact" in error for error in bundle_module.obt_eligibility_errors(data))

    def test_aliases_cannot_split_statement_timings(self):
        data = _obt_exact_bundle(("power", 1, 1, None), ("power", 2, 2, None))
        next(row for row in data["queries"] if row["id"] == "14a")["id"] = "Q14a"
        assert any("unexpected TPC-DS OBT" in error for error in bundle_module.obt_eligibility_errors(data))

    @pytest.mark.parametrize("field", ["errors", "outstanding_work"])
    def test_completed_streams_cannot_hide_throughput_failures(self, field):
        data = _obt_exact_bundle(("power", 1, 0, None), ("throughput", 1, 1, 1001))
        data["phases"]["throughput_test"][field] = ["failed"]
        assert any("outstanding work" in error for error in bundle_module.obt_eligibility_errors(data))

    def test_rejects_whole_missing_power_iteration(self):
        data = _obt_exact_bundle(("power", 1, 1, None), ("power", 3, 3, None))
        data["run"]["iterations"] = 3
        assert any("Incomplete" in error for error in bundle_module.obt_eligibility_errors(data))

    def test_obt_rejects_unlabelled_iterations_and_completed_maintenance(self):
        data = _obt_exact_bundle(("power", 1, 1, None), ("power", 2, 2, None))
        del data["queries"][0]["run_type"]
        data["phases"]["maintenance_test"] = {"status": "COMPLETED"}
        errors = bundle_module.obt_eligibility_errors(data)
        assert any("run_type" in error for error in errors)
        assert any("maintenance_test" in error for error in errors)

    def test_second_throughput_round_uses_cumulative_ids(self):
        data = _obt_exact_bundle(("power", 1, 0, None), ("throughput", 1, 1, 1001), ("throughput", 1, 2, 1002))
        data["version"] = "2.9"
        for row in data["queries"]:
            if row["stream"] == 2:
                row["run"] = 2
        first = data["phases"]["throughput_test"]
        data["config"]["streams"] = 1
        first["num_streams"] = 1
        data["phases"]["throughput_test_2"] = {**first, "stream_results": [first["stream_results"].pop()]}
        assert not bundle_module.obt_eligibility_errors(data)
        vr = ValidationResult("obt")
        _validate_bundle(data, vr)
        assert vr.ok, vr.errors

    def test_eligibility_requires_query_rows_and_a_shipped_reference(self):
        data = _obt_exact_bundle(("power", 1, 0, None))
        del data["queries"]
        assert any("scored query rows" in error for error in bundle_module.obt_eligibility_errors(data))

    @pytest.mark.parametrize("variant", ["unshipped_scale", "other_stamp", "other_generation", "dataframe"])
    def test_bundles_without_exact_evidence_stay_unranked_not_invalid(self, variant):
        data = _obt_exact_bundle(("power", 1, 0, None))
        data["summary"]["validation"] = "no_reference"
        if variant == "unshipped_scale":
            data["benchmark"]["scale_factor"] = 10
        elif variant == "other_stamp":
            data["benchmark"]["data_generation_hash"] = "a" * 64
        elif variant == "other_generation":
            data["validation"]["stream_checks"]["references"][0]["query_generation_hash"] = "b" * 64
        else:
            data["config"]["mode"] = "dataframe"
            data["queries"][0]["id"] = "not_an_obt_statement"
        assert bundle_module.obt_eligibility_errors(data) == []
        vr = ValidationResult("obt")
        bundle_module._validate_obt_workloads(data, vr)
        assert vr.errors == []

    def test_dataframe_mode_cannot_self_certify_a_pass(self):
        data = _obt_exact_bundle(("power", 1, 0, None))
        data["config"]["mode"] = "dataframe"
        assert any("shipped row-count reference" in error for error in bundle_module.obt_eligibility_errors(data))
        vr = ValidationResult("obt")
        _validate_bundle(data, vr)
        assert any("shipped row-count reference" in error for error in vr.errors)

    def test_dataframe_row_passes_cannot_back_a_no_reference_bundle(self):
        data = _obt_exact_bundle(("power", 1, 0, None))
        data["config"]["mode"] = "dataframe"
        data["summary"]["validation"] = "no_reference"
        assert bundle_module.obt_eligibility_errors(data) == []
        vr = ValidationResult("obt")
        _validate_bundle(data, vr)
        assert any("contradicts the recorded row-count evidence" in error for error in vr.errors)

    def test_unshipped_seed_stays_no_reference_and_cannot_claim_a_pass(self):
        data = _obt_exact_bundle(("power", 1, 0, None))
        data["config"]["seed"] = 7
        assert any("shipped row-count reference" in error for error in bundle_module.obt_eligibility_errors(data))
        data["summary"]["validation"] = "no_reference"
        assert bundle_module.obt_eligibility_errors(data) == []

    def test_no_reference_bundle_still_checks_second_round_streams(self):
        data = _obt_exact_bundle(("power", 1, 0, None), ("throughput", 1, 1, 1001))
        data["summary"]["validation"] = "no_reference"
        data["benchmark"]["scale_factor"] = 10
        first = data["phases"]["throughput_test"]
        data["phases"]["throughput_test_2"] = {**first, "stream_results": first["stream_results"] * 2}
        data["phases"]["maintenance_test_2"] = {"status": "NOT_RUN"}
        vr = ValidationResult("obt")
        bundle_module._validate_second_round_phases(data, vr)
        assert any("throughput_test_2 ran 2 streams" in error for error in vr.errors)

    def test_unverifiable_pass_claim_is_invalid(self):
        data = _obt_exact_bundle(("power", 1, 0, None))
        data["benchmark"]["scale_factor"] = 10
        assert any("shipped row-count reference" in error for error in bundle_module.obt_eligibility_errors(data))

    def test_rejects_declared_throughput_stream_with_no_rows(self):
        data = _obt_exact_bundle(("power", 1, 0, None), ("throughput", 1, 1, 1001))
        data["phases"]["throughput_test"]["stream_results"].append({"stream_id": 2, "success": True})
        vr = ValidationResult("obt")
        _validate_bundle(data, vr)
        assert any("('throughput', 1, 1, 2) covers 0 of 93" in error for error in vr.errors), vr.errors

    @pytest.mark.parametrize("bad_ms", [0, -1.5, float("nan"), float("inf")])
    def test_rejects_nonpositive_or_nonfinite_duration_without_skipping_checks(self, bad_ms):
        data = _obt_exact_bundle(("power", 1, 0, None))
        row = data["queries"][0]
        row["ms"] = bad_ms
        row["row_count_validation"]["actual"] = row["rows"] + 1
        duplicate = dict(row)
        data["queries"].append(duplicate)
        data["validation"]["stream_checks"]["checks"]["exact"] += 1
        vr = ValidationResult("obt")
        _validate_bundle(data, vr)
        assert any("nonpositive or nonfinite duration" in error for error in vr.errors), vr.errors
        assert any("duplicates TPC-DS OBT statement" in error for error in vr.errors), vr.errors
        assert any("must return" in error for error in vr.errors), vr.errors

    def test_rejects_mismatched_stream_check_totals(self):
        data = _obt_exact_bundle(("power", 1, 0, None))
        data["validation"]["stream_checks"]["checks"]["exact"] = 92
        vr = ValidationResult("obt")
        _validate_bundle(data, vr)
        assert any("does not match bundle query rows" in error for error in vr.errors), vr.errors

    def test_claimed_pass_without_receipt_is_rejected_by_the_publisher(self, tmp_path):
        from benchbox.core.publishing.bundle_publisher import BundlePublisher
        from benchbox.core.publishing.store import PublicationStore

        data = _obt_exact_bundle(("power", 1, 0, None))
        data.pop("validation")
        data["summary"]["validation"] = "passed"
        bundle_path = tmp_path / "tpcds_obt_fake.json"
        bundle_path.write_text(json.dumps(data), encoding="utf-8")

        dest = tmp_path / "published"
        pub = BundlePublisher(dest, store=PublicationStore(tmp_path / "store.json")).publish(bundle_path)
        assert not pub.success
        assert not dest.exists()


def _normalized_cost_block(cost: str | None = "1.25", status: str = "normalized") -> dict:
    billing_unit = "node_hour" if status == "normalized" else "not_applicable"
    pricing_region = "us-east-1" if status == "normalized" else "not_applicable"
    return {
        "normalized_cost_usd": cost,
        "cost_model_version": "2026.05.0",
        "cost_model_source": "benchbox.core.cost.pricing",
        "cost_scope": "compute_only",
        "cost_status": status,
        "billing_unit": billing_unit,
        "pricing_region": pricing_region,
        "deployment": {
            "cloud_provider": "aws" if status == "normalized" else None,
            "cloud_region": "us-east-1" if status == "normalized" else None,
            "instance_type": "r7i.4xlarge" if status == "normalized" else None,
            "node_count": 2 if status == "normalized" else None,
        },
    }


@pytest.fixture
def valid_bundle_file(tmp_path: Path) -> Path:
    p = tmp_path / "tpch_result.json"
    p.write_text(json.dumps(_minimal_bundle()), encoding="utf-8")
    return p


@pytest.fixture
def bundle_dir(tmp_path: Path) -> Path:
    d = tmp_path / "bundles"
    d.mkdir()
    (d / "tpch_result.json").write_text(json.dumps(_minimal_bundle()), encoding="utf-8")
    return d


def test_checked_in_corpus_satisfies_public_integrity_policy() -> None:
    repo_root = Path(__file__).resolve().parents[3]
    paths = discover_bundles(repo_root / "results-data" / "bundles")
    results = validate_bundles(paths, allow_partial_validation=True)
    failures = {result.path: result.errors for result in results if not result.ok}

    assert not failures


class TestValidateBundle:
    def test_valid_bundle_passes(self):
        vr = ValidationResult("test")
        _validate_bundle(_minimal_bundle(), vr)
        assert vr.ok
        assert len(vr.errors) == 0

    def _databricks_bundle(self) -> dict:
        data = _minimal_bundle()
        data["platform"] = {"name": "databricks"}
        return data

    def test_pre_cutoff_untuned_z_order_warns(self):
        data = self._databricks_bundle()
        data["platform"]["config"] = {"databricks_clustering_strategy": "z_order"}
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert vr.ok, vr.errors
        assert any("provenance cutoff" in warning for warning in vr.warnings)

    @pytest.mark.parametrize(
        "platform",
        [
            {
                "name": "databricks",
                "config": {"databricks_clustering_strategy": "z_order"},
                "tuning": {"tuning_source": "explicit_file"},
            },
            {"name": "databricks", "config": {"databricks_clustering_strategy": "none"}},
            {"name": "duckdb", "config": {"databricks_clustering_strategy": "z_order"}},
        ],
    )
    def test_cutoff_warn_only_for_untuned_pre_provenance_z_order(self, platform):
        data = _minimal_bundle()
        data["platform"] = platform
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert vr.ok, vr.errors
        assert not any("provenance cutoff" in warning for warning in vr.warnings)

    @pytest.mark.parametrize("tuning", [{"validation_status": "not_applicable"}, {}])
    def test_untuned_status_only_tuning_block_still_warns(self, tuning):
        data = self._databricks_bundle()
        data["platform"]["config"] = {"databricks_clustering_strategy": "z_order"}
        data["platform"]["tuning"] = tuning
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert vr.ok, vr.errors
        assert any("provenance cutoff" in warning for warning in vr.warnings)

    @pytest.mark.parametrize(
        "tuning",
        [{"requested": {"table_tunings": {"t": {}}}}, {"source": "yaml", "hash": "a" * 64}],
    )
    def test_requested_or_legacy_tuning_evidence_suppresses_the_warning(self, tuning):
        data = self._databricks_bundle()
        data["platform"]["config"] = {"databricks_clustering_strategy": "z_order"}
        data["platform"]["tuning"] = tuning
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert vr.ok, vr.errors
        assert not any("provenance cutoff" in warning for warning in vr.warnings)

    def test_post_cutoff_z_order_does_not_warn(self):
        data = self._databricks_bundle()
        data["platform"]["config"] = {"databricks_clustering_strategy": "z_order"}
        data["export"] = {"benchbox_version": "0.5.0"}
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert vr.ok, vr.errors
        assert not any("provenance cutoff" in warning for warning in vr.warnings)

    def test_valid_schema_2_2_row_count_validation_passes(self):
        data = _minimal_bundle()
        data["version"] = "2.2"
        data["queries"][0].update(
            {
                "rows": 4,
                "row_count_validation": {"status": "PASSED", "expected": 4, "actual": 4},
            }
        )
        vr = ValidationResult("test")

        _validate_bundle(data, vr)

        assert vr.ok, vr.errors

    def test_row_count_validation_requires_schema_2_2(self):
        data = _minimal_bundle()
        data["version"] = "2.1"
        data["queries"][0].update(
            {
                "rows": 4,
                "row_count_validation": {"status": "PASSED", "expected": 4, "actual": 4},
            }
        )
        vr = ValidationResult("test")

        _validate_bundle(data, vr)

        assert not vr.ok
        assert any("row_count_validation requires schema version 2.2" in error for error in vr.errors)

    @pytest.mark.parametrize(
        "evidence",
        [
            [],
            {"status": "PASSED", "expected": 4},
            {"status": "PASSED", "expected": 4, "actual": 4, "unexpected": True},
            {"status": "UNKNOWN", "expected": 4, "actual": 4},
            {"status": "PASSED", "expected": -1, "actual": 4},
            {"status": "PASSED", "expected": 4.0, "actual": 4},
            {"status": "PASSED", "expected": 4, "actual": 3},
            {"status": "PASSED", "expected": 5, "actual": 4},
            {"status": "PASSED", "expected": 4, "actual": 4, "warning": "x" * 501},
        ],
    )
    def test_malformed_row_count_validation_is_rejected(self, evidence):
        data = _minimal_bundle()
        data["version"] = "2.2"
        data["queries"][0].update({"rows": 4, "row_count_validation": evidence})
        vr = ValidationResult("test")

        _validate_bundle(data, vr)

        assert not vr.ok
        assert any("row_count_validation" in error for error in vr.errors)

    @pytest.mark.parametrize("status", ["FAILED", "SKIPPED", "ERROR"])
    def test_non_passed_row_count_validation_rejected_when_summary_validation_passed(self, status: str):
        data = _minimal_bundle()
        data["version"] = "2.2"
        data["summary"]["validation"] = "passed"
        data["queries"][0].update(
            {
                "rows": 4,
                "row_count_validation": {"status": status, "expected": None, "actual": 4},
            }
        )
        vr = ValidationResult("test")

        _validate_bundle(data, vr)

        assert not vr.ok
        assert any("summary.validation='passed' contradicts" in error for error in vr.errors)

    @pytest.mark.parametrize(
        "warning",
        [
            "data refreshed: query '2' ran after refresh functions changed the 'tpch' data",
            "within tolerance: row count 18233 against reference count 18314 is not an exact match",
            "within range: row count 42 passed the accepted range check; no single reference count applies",
        ],
    )
    def test_documented_skipped_row_counts_beside_passed_row_counts_are_consistent_with_summary_passed(
        self, warning: str
    ):
        data = _minimal_bundle()
        data["version"] = "2.2"
        data["summary"]["validation"] = "passed"
        data["queries"][0].update({"rows": 4, "row_count_validation": {"status": "PASSED", "expected": 4, "actual": 4}})
        data["queries"][1].update(
            {
                "rows": 5,
                "row_count_validation": {
                    "status": "SKIPPED",
                    "expected": None,
                    "actual": 5,
                    "warning": warning,
                },
            }
        )
        vr = ValidationResult("test")

        _validate_bundle(data, vr)

        assert vr.ok, vr.errors

    @pytest.mark.parametrize(
        "warning",
        [
            None,
            "Validation skipped for query '2' (marked as skip in expected results)",
            "Query '2' ran with stream-seeded parameters that differ from the answer-set parameters.",
        ],
    )
    def test_undocumented_skipped_row_count_contradicts_summary_passed_beside_passed_ones(self, warning):
        data = _minimal_bundle()
        data["version"] = "2.2"
        data["summary"]["validation"] = "passed"
        data["queries"][0].update({"rows": 4, "row_count_validation": {"status": "PASSED", "expected": 4, "actual": 4}})
        skipped = {"status": "SKIPPED", "expected": None, "actual": 5}
        if warning is not None:
            skipped["warning"] = warning
        data["queries"][1].update({"rows": 5, "row_count_validation": skipped})
        vr = ValidationResult("test")

        _validate_bundle(data, vr)

        assert any("1 row count skipped without a documented reason" in error for error in vr.errors)

    def test_summary_passed_is_rejected_when_every_row_count_was_skipped(self):
        data = _minimal_bundle()
        data["version"] = "2.2"
        data["summary"]["validation"] = "passed"
        data["queries"][0].update(
            {"rows": 4, "row_count_validation": {"status": "SKIPPED", "expected": None, "actual": 4}}
        )
        vr = ValidationResult("test")

        _validate_bundle(data, vr)

        assert not vr.ok
        assert any("skipped without a documented reason" in error for error in vr.errors)

    def test_unvalidated_row_count_is_named_distinctly_when_summary_validation_passed(self):
        data = _minimal_bundle()
        data["version"] = "2.2"
        data["summary"]["validation"] = "passed"
        data["queries"][0].update(
            {
                "rows": 4,
                "row_count_validation": {"status": "UNVALIDATED", "expected": None, "actual": 4},
            }
        )
        vr = ValidationResult("test")

        _validate_bundle(data, vr)

        assert not vr.ok
        assert any("1 unvalidated row count" in e for e in vr.errors)
        assert any("1 query unvalidated" in warning for warning in vr.warnings)

    def test_unvalidated_row_count_is_listed_in_a_warning_for_a_non_passed_bundle(self):
        data = _minimal_bundle()
        data["version"] = "2.2"
        data["summary"]["validation"] = "not_validated"
        data["queries"][0].update(
            {
                "rows": 4,
                "row_count_validation": {"status": "UNVALIDATED", "expected": None, "actual": 4},
            }
        )
        vr = ValidationResult("test")

        _validate_bundle(data, vr)

        assert any("1 query unvalidated" in warning and "not counted as passed" in warning for warning in vr.warnings)
        assert not any("row_count_validation.status is invalid" in e for e in vr.errors)

    def test_unvalidated_row_count_must_not_carry_an_expected_count(self):
        data = _minimal_bundle()
        data["version"] = "2.2"
        data["queries"][0].update(
            {
                "rows": 4,
                "row_count_validation": {"status": "UNVALIDATED", "expected": 4, "actual": 4},
            }
        )
        vr = ValidationResult("test")

        _validate_bundle(data, vr)

        assert any("UNVALIDATED must not carry an expected count" in e for e in vr.errors)

    def test_absent_optional_extension_blocks_pass(self):
        vr = ValidationResult("test")
        _validate_bundle(_minimal_bundle(), vr)
        assert vr.ok, vr.errors

    @pytest.mark.parametrize(
        "environment",
        [
            {
                "client_link": {
                    "collection_status": "available",
                    "source": "observed",
                    "client_region": "us-east-1",
                    "client_cloud": "aws",
                    "statement_overhead_ms": {"samples": 5, "min": 1.42, "median": 1.68},
                }
            },
            {"client_link": {"collection_status": "unavailable"}},
            {"other": 1},
        ],
    )
    def test_well_formed_client_link_passes(self, environment):
        data = _minimal_bundle()
        data["environment"] = environment
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert vr.ok, vr.errors

    @pytest.mark.parametrize(
        "environment",
        [
            "not-a-dict",
            {"client_link": "not-a-dict"},
            {"client_link": {}},
            {"client_link": {"collection_status": 42}},
            {"client_link": {"collection_status": "available", "client_region": 42}},
            {
                "client_link": {
                    "collection_status": "available",
                    "statement_overhead_ms": {"samples": "five"},
                }
            },
            {
                "client_link": {
                    "collection_status": "available",
                    "statement_overhead_ms": {"samples": -1, "min": -0.5},
                }
            },
        ],
    )
    def test_malformed_client_link_is_rejected(self, environment):
        data = _minimal_bundle()
        data["environment"] = environment
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert not vr.ok

    def test_unknown_collection_status_warns_only(self):
        data = _minimal_bundle()
        data["environment"] = {"client_link": {"collection_status": "future-status"}}
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert vr.ok, vr.errors
        assert any("collection_status" in warning for warning in vr.warnings)

    @pytest.mark.parametrize(
        "tables",
        [
            {"orders": {"rows": 10, "load_ms": 12.5}},
            {"orders": {"rows": 10, "load_ms": 0}},
            {"orders": {"rows": 10}},
        ],
    )
    def test_well_formed_tables_block_passes(self, tables):
        data = _minimal_bundle()
        data["tables"] = tables
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert vr.ok, vr.errors

    @pytest.mark.parametrize(
        "tables",
        [
            "not-a-dict",
            {"orders": "not-a-dict"},
            {"orders": {"rows": "many"}},
            {"orders": {"rows": -1}},
            {"orders": {"load_ms": "fast"}},
            {"orders": {"load_ms": True}},
            {"orders": {"load_ms": -1}},
        ],
    )
    def test_malformed_tables_block_is_rejected(self, tables):
        data = _minimal_bundle()
        data["tables"] = tables
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert not vr.ok

    def test_unknown_clustering_strategy_warns_only(self):
        data = _minimal_bundle()
        data["platform"]["config"] = {"databricks_clustering_strategy": "future-strategy"}
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert vr.ok, vr.errors
        assert any("databricks_clustering_strategy" in warning for warning in vr.warnings)

    @pytest.mark.parametrize(
        "config",
        [
            "not-a-dict",
            {"databricks_clustering_strategy": 42},
        ],
    )
    def test_malformed_platform_config_clustering_is_rejected(self, config):
        data = _minimal_bundle()
        data["platform"]["config"] = config
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert not vr.ok

    def test_public_private_path_is_rejected_by_cli_boundary(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        bundle_path = tmp_path / "tpch_result.json"
        payload = _minimal_bundle()
        payload["platform"]["working_dir"] = "/Users/alice/private-run"
        bundle_path.write_text(json.dumps(payload), encoding="utf-8")

        assert main([str(bundle_path)]) == 1
        output = capsys.readouterr().out
        assert "FAIL" in output
        assert "Users/alice" not in output
        assert "working_dir" in output

    def test_missing_top_level_keys(self):
        data = {"version": "2.1"}
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert not vr.ok
        assert any("Missing required top-level keys" in e for e in vr.errors)

    def test_result_schema_version_accepted_without_legacy_version(self):
        data = _minimal_bundle()
        del data["version"]
        data["result_schema_version"] = "2.2"
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert vr.ok

    def test_missing_result_schema_version_and_legacy_version_rejected(self):
        data = _minimal_bundle()
        del data["version"]
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert not vr.ok
        assert any("Missing required top-level keys" in e and "result_schema_version" in e for e in vr.errors)

    def test_both_result_schema_version_and_legacy_version_accepted(self):
        data = _minimal_bundle()
        data["result_schema_version"] = "2.2"
        data["version"] = "2.2"
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert vr.ok

    def test_bad_version(self):
        data = _minimal_bundle()
        data["version"] = "1.0"
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert not vr.ok
        assert any("Unsupported schema version" in e for e in vr.errors)

    def test_missing_run_keys(self):
        data = _minimal_bundle()
        data["run"] = {"id": "x"}
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert not vr.ok
        assert any("Missing keys in 'run'" in e for e in vr.errors)

    def test_negative_total_duration(self):
        data = _minimal_bundle()
        data["run"]["total_duration_ms"] = -100
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert not vr.ok
        assert any("Negative total_duration_ms" in e for e in vr.errors)

    def test_missing_benchmark_keys(self):
        data = _minimal_bundle()
        data["benchmark"] = {"name": "TPC-H"}
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert not vr.ok
        assert any("Missing keys in 'benchmark'" in e for e in vr.errors)

    def test_negative_scale_factor(self):
        data = _minimal_bundle()
        data["benchmark"]["scale_factor"] = -1
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert not vr.ok
        assert any("scale_factor must be positive" in e for e in vr.errors)

    def test_missing_platform_name(self):
        data = _minimal_bundle()
        data["platform"] = {"version": "1.0"}
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert not vr.ok
        assert any("Missing keys in 'platform'" in e for e in vr.errors)

    def test_unknown_benchmark_warns_and_is_undetermined(self):
        data = _minimal_bundle()
        data["benchmark"]["id"] = "my-custom-bench"
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert vr.errors == ["result admission is undetermined: missing scale_registry_entry"]
        assert any("Unknown benchmark id" in w for w in vr.warnings)

    @pytest.mark.parametrize("benchmark_id", ["flightdata", "tsbs_devops"])
    def test_current_benchmark_ids_do_not_warn(self, benchmark_id: str):
        data = _minimal_bundle()
        data["benchmark"]["id"] = benchmark_id
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert vr.ok
        assert not any("Unknown benchmark id" in w for w in vr.warnings)

    @pytest.mark.parametrize("benchmark_id", ["tpcdi", "TPCDI", " tpcdi", "TPC-DI", "tpc_di"])
    def test_tpcdi_bundle_is_refused_with_the_owner_text(self, benchmark_id: str, monkeypatch):
        from tests.fixtures.tpcdi_result import close_tpcdi_status

        close_tpcdi_status(monkeypatch)
        data = _minimal_bundle()
        data["benchmark"]["id"] = benchmark_id
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert not vr.ok
        assert "TPC-DI bundles are not accepted while BenchBox reworks TPC-DI." in vr.errors

    def test_unknown_platform_warns(self):
        data = _minimal_bundle()
        data["platform"]["name"] = "MyNewDB"
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert vr.ok
        assert any("Unknown platform name" in w for w in vr.warnings)

    @pytest.mark.parametrize("platform_name", ["pg_duckdb", "pg_mooncake"])
    def test_current_pg_extension_platform_names_do_not_warn(self, platform_name: str):
        data = _minimal_bundle()
        data["platform"]["name"] = platform_name
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert vr.ok
        assert not any("Unknown platform name" in w for w in vr.warnings)

    def test_missing_public_validation_status_fails(self):
        data = _minimal_bundle()
        del data["summary"]["validation"]
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert not vr.ok
        assert any("summary.validation is required" in e for e in vr.errors)

    @pytest.mark.parametrize("status", ["not_run", "uncertain", "unknown", "partial"])
    def test_non_clean_public_validation_status_fails(self, status: str):
        data = _minimal_bundle()
        data["summary"]["validation"] = status
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert not vr.ok
        assert any("summary.validation must be 'passed'" in e for e in vr.errors)

    def test_partial_validation_allowed_only_when_flagged(self):
        data = _minimal_bundle()
        data["summary"]["validation"] = "partial"
        community = ValidationResult("community")
        _validate_bundle(data, community)
        assert not community.ok
        mirror = ValidationResult("mirror")
        _validate_bundle(data, mirror, allow_partial_validation=True)
        assert mirror.ok, mirror.errors
        failed = ValidationResult("failed")
        data_failed = _minimal_bundle()
        data_failed["summary"]["validation"] = "failed"
        _validate_bundle(data_failed, failed, allow_partial_validation=True)
        assert not failed.ok

    @staticmethod
    def _obt_bundle(platform: str, failed_ids: list[str]) -> dict:
        data = _minimal_bundle()
        data["benchmark"]["id"] = "tpcds_obt"
        data["platform"]["name"] = platform
        data["summary"]["validation"] = "partial"
        data.setdefault("execution", {})["driver_version_actual"] = "4.1.6"
        rows = [{"id": str(i), "ms": 100 + i, "status": "SUCCESS"} for i in range(1, 6)]
        rows += [{"id": qid, "ms": 0, "status": "FAILED"} for qid in failed_ids]
        data["queries"] = rows
        data["summary"]["queries"] = {"total": len(rows), "passed": 5, "failed": len(failed_ids)}
        return data

    def test_documented_platform_query_exclusions_accept_partial_summary(self):
        vr = ValidationResult("test")
        _validate_bundle(self._obt_bundle("ClickHouse Local", ["41", "44"]), vr, internal_source=True)
        assert not any("summary.validation" in e for e in vr.errors), vr.errors

    def test_documented_exclusions_do_not_relax_community_admission(self):
        vr = ValidationResult("community")
        _validate_bundle(self._obt_bundle("ClickHouse Local", ["41", "44"]), vr)
        assert any("summary.validation must be 'passed'" in e for e in vr.errors)

    def test_documented_platform_query_exclusions_reject_other_driver_versions_and_summary_drift(self):
        other_driver = self._obt_bundle("ClickHouse Local", ["41", "44"])
        other_driver["execution"]["driver_version_actual"] = "4.2.0"
        drifted = self._obt_bundle("ClickHouse Local", ["41", "44"])
        drifted["summary"]["queries"]["failed"] = 5
        for data in (other_driver, drifted):
            vr = ValidationResult("test")
            _validate_bundle(data, vr, internal_source=True)
            assert any("summary.validation must be 'passed'" in e for e in vr.errors)

    def test_documented_platform_query_exclusions_still_run_clean_bundle_checks(self):
        data = self._obt_bundle("ClickHouse Local", ["41", "44"])
        data["queries"][0]["row_count_validation"] = {"status": "FAILED"}
        vr = ValidationResult("test")
        _validate_bundle(data, vr, internal_source=True)
        assert any("1 failed row-count check" in e for e in vr.errors), vr.errors

    @pytest.mark.parametrize(
        ("platform", "failed_ids"),
        [("ClickHouse Local", ["41", "45"]), ("DuckDB", ["41", "44"]), ("ClickHouse Local", [])],
    )
    def test_undocumented_failures_keep_partial_summary_rejected(self, platform: str, failed_ids: list[str]):
        vr = ValidationResult("test")
        _validate_bundle(self._obt_bundle(platform, failed_ids), vr, internal_source=True)
        assert any("summary.validation must be 'passed'" in e for e in vr.errors)

    def test_not_run_validation_allowed_only_for_trusted_mirror(self):
        data = _minimal_bundle()
        data["summary"]["validation"] = "not_run"
        community = ValidationResult("community")
        _validate_bundle(data, community)
        assert not community.ok
        mirror = ValidationResult("mirror")
        _validate_bundle(data, mirror, allow_partial_validation=True)
        assert mirror.ok, mirror.errors

    def test_passed_validation_rejects_summary_failed_measurements(self):
        data = _minimal_bundle()
        data["summary"]["queries"] = {"total": 2, "passed": 1, "failed": 1}
        vr = ValidationResult("test")

        _validate_bundle(data, vr)

        assert not vr.ok
        assert any("1 failed measurement query" in error for error in vr.errors)

    def test_passed_validation_rejects_failed_measurement_row(self):
        data = _minimal_bundle()
        data["queries"][0]["status"] = "FAILED"
        vr = ValidationResult("test")

        _validate_bundle(data, vr)

        assert not vr.ok
        assert any("1 failed measurement query" in error for error in vr.errors)

    def test_validation_claim_rejects_unrun_validation_phase(self):
        data = _minimal_bundle()
        data["phases"] = {"validation": {"status": "NOT_RUN"}}
        vr = ValidationResult("test")

        _validate_bundle(data, vr)

        assert not vr.ok
        assert any(
            "summary.validation='passed' contradicts phases.validation.status='not_run'" in error for error in vr.errors
        )

    def test_validation_claim_refuses_absent_phases_in_a_current_result(self):
        data = _minimal_bundle()
        data["version"] = "2.4"
        del data["phases"]
        vr = ValidationResult("test")

        _validate_bundle(data, vr)

        assert "result admission is undetermined: missing phases" in vr.errors

    @pytest.mark.parametrize(
        "phases",
        [None, {}, {"validation": {}}, {"validation": "NOT_RUN"}, {"validation": {"status": []}}],
        ids=["non_dict", "missing_validation", "missing_status", "non_dict_validation", "non_string_status"],
    )
    def test_validation_claim_rejects_malformed_or_incomplete_phases(self, phases):
        data = _minimal_bundle()
        data["phases"] = phases
        vr = ValidationResult("test")

        _validate_bundle(data, vr)

        assert not vr.ok
        assert any(
            "summary.validation='passed' contradicts phases.validation.status='unknown'" in error for error in vr.errors
        )

    @pytest.mark.parametrize(
        "phase_status",
        ["FAILED", "PARTIAL", "COMPLETED"],
        ids=["failed", "incompatible_partial", "unrecognized"],
    )
    def test_passed_validation_claim_rejects_non_clean_phase_status(self, phase_status: str):
        data = _minimal_bundle()
        data["phases"]["validation"]["status"] = phase_status
        vr = ValidationResult("test")

        _validate_bundle(data, vr)

        assert not vr.ok
        assert any(
            f"summary.validation='passed' contradicts phases.validation.status={phase_status.lower()!r}" in error
            for error in vr.errors
        )

    @pytest.mark.parametrize("phase_status", ["PASSED", "PARTIAL"])
    def test_partial_claim_accepts_compatible_validation_phase_on_trusted_mirror(self, phase_status: str):
        data = _minimal_bundle()
        data["summary"]["validation"] = "partial"
        data["phases"]["validation"]["status"] = phase_status
        vr = ValidationResult("mirror")

        _validate_bundle(data, vr, allow_partial_validation=True)

        assert vr.ok, vr.errors

    def test_partial_claim_rejects_non_dict_validation_phase_on_trusted_mirror(self):
        data = _minimal_bundle()
        data["summary"]["validation"] = "partial"
        data["phases"]["validation"] = "NOT_RUN"
        vr = ValidationResult("mirror")

        _validate_bundle(data, vr, allow_partial_validation=True)

        assert not vr.ok
        assert any(
            "summary.validation='partial' contradicts phases.validation.status='unknown'" in error
            for error in vr.errors
        )

    def test_partial_claim_rejects_unrun_validation_phase_on_trusted_mirror(self):
        data = _minimal_bundle()
        data["summary"]["validation"] = "partial"
        data["phases"] = {"validation": {"status": "not_run"}}
        vr = ValidationResult("mirror")

        _validate_bundle(data, vr, allow_partial_validation=True)

        assert not vr.ok
        assert any(
            "summary.validation='partial' contradicts phases.validation.status='not_run'" in error
            for error in vr.errors
        )

    def test_failed_warmup_does_not_contradict_successful_measurements(self):
        data = _minimal_bundle()
        data["summary"]["queries"] = {"total": 23, "passed": 23, "failed": 0}
        data["queries"] = [
            {"id": "Q1", "ms": 0, "status": "FAILED", "run_type": "warmup"},
        ] + [{"id": f"Q{i}", "ms": 100, "status": "SUCCESS", "run_type": "measurement"} for i in range(1, 23)]
        vr = ValidationResult("test")

        _validate_bundle(data, vr)

        assert vr.ok, vr.errors

    def test_warmup_only_bundle_is_not_a_public_measurement(self):
        data = _minimal_bundle()
        data["summary"]["queries"] = {"total": 1, "passed": 1, "failed": 0}
        data["queries"] = [{"id": "Q1", "ms": 100, "status": "SUCCESS", "run_type": "warmup"}]
        vr = ValidationResult("test")

        _validate_bundle(data, vr)

        assert not vr.ok
        assert any("at least one positive measurement timing" in error for error in vr.errors)

    def test_trusted_partial_allows_failed_measurements(self):
        data = _minimal_bundle()
        data["summary"]["validation"] = "partial"
        data["summary"]["queries"] = {"total": 2, "passed": 1, "failed": 1}
        data["queries"][0]["status"] = "FAILED"
        vr = ValidationResult("test")

        _validate_bundle(data, vr, allow_partial_validation=True)

        assert vr.ok, vr.errors

    def test_translation_fallback_fails_public_submission(self):
        data = _minimal_bundle()
        data["execution"] = {"translation": {"status": "fallback", "strict_mode": False}}
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert not vr.ok
        assert any("execution.translation.status='fallback'" in e for e in vr.errors)

    def _translation_bundle(self, runtime):
        data = _minimal_bundle()
        translation = {"status": "success", "strict_mode": False}
        if runtime is not None:
            translation["runtime"] = runtime
        data["execution"] = {"translation": translation}
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        return vr

    def test_translation_without_runtime_is_accepted(self):
        vr = self._translation_bundle(None)
        assert vr.ok, vr.errors

    def test_translation_runtime_is_accepted(self):
        runtime = {
            "distribution": "benchbox-sqlglot",
            "version": "30.25.0.2",
            "fork_sha": "a" * 40,
            "upstream_sha": "b" * 40,
            "wheel_sha256": "c" * 64,
        }
        vr = self._translation_bundle(runtime)
        assert vr.ok, vr.errors

    @pytest.mark.parametrize(
        "runtime, fragment",
        [
            ("30.25.0.2", "execution.translation.runtime must be an object"),
            ({"distribution": "d", "fork_sha": "a", "upstream_sha": "b", "wheel_sha256": "c"}, "runtime.version"),
            (
                {"distribution": "d", "version": 30, "fork_sha": "a", "upstream_sha": "b", "wheel_sha256": "c"},
                "runtime.version",
            ),
            (
                {"distribution": "d", "version": "1", "fork_sha": "", "upstream_sha": "b", "wheel_sha256": "c"},
                "runtime.fork_sha",
            ),
        ],
    )
    def test_malformed_translation_runtime_is_rejected(self, runtime, fragment):
        vr = self._translation_bundle(runtime)
        assert not vr.ok
        assert any(fragment in e for e in vr.errors)

    def test_all_zero_timings_fails(self):
        data = _minimal_bundle()
        data["queries"] = [
            {"id": "Q1", "ms": 0, "status": "SUCCESS"},
            {"id": "Q2", "ms": 0, "status": "SUCCESS"},
        ]
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert not vr.ok
        assert any("All query timings are 0ms" in e for e in vr.errors)

    def test_all_zero_failed_and_skipped_timings_fail(self):
        data = _minimal_bundle()
        data["summary"]["queries"] = {"total": 3, "passed": 0, "failed": 3}
        data["queries"] = [
            {"id": "Q1", "ms": 0, "status": "FAILED"},
            {"id": "Q2", "ms": 0, "status": "SKIPPED"},
            {"id": "Q3", "ms": 0, "status": "SUCCESS"},
        ]
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert not vr.ok
        assert any("All query timings are 0ms" in e for e in vr.errors)

    def test_positive_sub_millisecond_timing_passes(self):
        data = _minimal_bundle()
        data["queries"] = [{"id": f"Q{i}", "ms": 0.04, "status": "SUCCESS"} for i in range(1, 23)]
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert vr.ok

    def test_negative_query_duration_fails(self):
        data = _minimal_bundle()
        data["queries"][0]["ms"] = -50
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert not vr.ok
        assert any("negative duration" in e for e in vr.errors)

    def test_missing_query_keys_fails(self):
        data = _minimal_bundle()
        data["queries"] = [{"id": "Q1"}]
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert not vr.ok
        assert any("missing keys" in e for e in vr.errors)

    def test_empty_queries_fail(self):
        data = _minimal_bundle()
        data["summary"]["queries"] = {"total": 0, "passed": 0, "failed": 0}
        data["queries"] = []
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert not vr.ok
        assert any("queries array must not be empty" in error for error in vr.errors)
        assert any("summary.queries.total must be greater than 0" in error for error in vr.errors)

    def test_user_supplied_cost_total_without_normalized_provenance_fails(self):
        data = _minimal_bundle()
        data["cost"] = {"total_usd": 1.25, "model": "manual"}

        vr = ValidationResult("test")
        _validate_bundle(data, vr)

        assert not vr.ok
        assert any("cost.total_usd" in e and "normalized_cost provenance" in e for e in vr.errors)

    def test_cost_total_with_matching_normalized_provenance_passes(self):
        data = _minimal_bundle()
        data["normalized_cost"] = _normalized_cost_block(cost="1.25")
        data["cost"] = {"total_usd": 1.25, "model": "estimated"}

        vr = ValidationResult("test")
        _validate_bundle(data, vr)

        assert vr.ok

    def test_cost_total_must_match_normalized_cost(self):
        data = _minimal_bundle()
        data["normalized_cost"] = _normalized_cost_block(cost="1.25")
        data["cost"] = {"total_usd": 1.50, "model": "estimated"}

        vr = ValidationResult("test")
        _validate_bundle(data, vr)

        assert not vr.ok
        assert any("must match normalized_cost.normalized_cost_usd" in e for e in vr.errors)

    def test_cost_total_with_unavailable_normalized_cost_fails(self):
        data = _minimal_bundle()
        data["normalized_cost"] = _normalized_cost_block(cost=None, status="unavailable")
        data["cost"] = {"total_usd": 0, "model": "estimated"}

        vr = ValidationResult("test")
        _validate_bundle(data, vr)

        assert not vr.ok
        assert any("cannot accompany cost_status 'unavailable'" in e for e in vr.errors)

    def test_cost_total_with_gateway_not_comparable_cost_fails(self):
        data = _minimal_bundle()
        data["normalized_cost"] = _normalized_cost_block(cost=None, status="not_comparable_gateway")
        data["cost"] = {"total_usd": 1, "model": "estimated"}

        vr = ValidationResult("test")
        _validate_bundle(data, vr)

        assert not vr.ok
        assert any("cannot accompany cost_status 'not_comparable_gateway'" in e for e in vr.errors)

    def test_gateway_not_comparable_cost_without_total_passes_and_rejects_a_value(self):
        data = _minimal_bundle()
        data["normalized_cost"] = _normalized_cost_block(cost=None, status="not_comparable_gateway")
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert vr.ok

        data["normalized_cost"] = _normalized_cost_block(cost="1.25", status="not_comparable_gateway")
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert any("'not_comparable_gateway' must not include normalized_cost_usd" in e for e in vr.errors)

    def test_gateway_routed_bundle_must_declare_not_comparable_cost(self):
        data = _minimal_bundle()
        data["platform"] = {**data["platform"], "gateway": {"name": "espresso", "routed": True}}
        data["normalized_cost"] = _normalized_cost_block(cost="1.25")
        data["cost"] = {"total_usd": 1.25, "model": "estimated"}

        vr = ValidationResult("test")
        _validate_bundle(data, vr)

        assert any("must declare normalized_cost.cost_status 'not_comparable_gateway'" in e for e in vr.errors)
        assert any("must not carry a cost total: cost.total_usd" in e for e in vr.errors)

    def test_gateway_routed_bundle_without_cost_block_fails(self):
        data = _minimal_bundle()
        data["platform"] = {**data["platform"], "gateway": {"name": "espresso", "routed": True}}
        data.pop("normalized_cost", None)
        data.pop("cost", None)

        vr = ValidationResult("test")
        _validate_bundle(data, vr)

        assert any(
            "must declare normalized_cost.cost_status 'not_comparable_gateway'; got None" in e for e in vr.errors
        )

    def test_gateway_routed_bundle_with_not_comparable_cost_passes(self):
        data = _minimal_bundle()
        data["platform"] = {**data["platform"], "gateway": {"name": "espresso", "routed": True}}
        data["normalized_cost"] = _normalized_cost_block(cost=None, status="not_comparable_gateway")

        vr = ValidationResult("test")
        _validate_bundle(data, vr)

        assert not any("gateway-routed" in e for e in vr.errors)

    def test_local_zero_cost_total_with_not_applicable_provenance_passes(self):
        data = _minimal_bundle()
        data["normalized_cost"] = _normalized_cost_block(cost="0", status="not_applicable_local")
        data["cost"] = {"total_usd": 0, "model": "estimated"}

        vr = ValidationResult("test")
        _validate_bundle(data, vr)

        assert vr.ok

    def test_non_benchbox_normalized_cost_source_fails(self):
        data = _minimal_bundle()
        data["normalized_cost"] = _normalized_cost_block(cost="1.25")
        data["normalized_cost"]["cost_model_source"] = "manual"
        data["cost"] = {"total_usd": 1.25, "model": "manual"}

        vr = ValidationResult("test")
        _validate_bundle(data, vr)

        assert not vr.ok
        assert any("cost_model_source" in e and "benchbox.core.cost.pricing" in e for e in vr.errors)

    def test_normalized_cost_total_requires_deployment_metadata(self):
        data = _minimal_bundle()
        data["normalized_cost"] = _normalized_cost_block(cost="1.25")
        del data["normalized_cost"]["deployment"]
        data["cost"] = {"total_usd": 1.25, "model": "estimated"}

        vr = ValidationResult("test")
        _validate_bundle(data, vr)

        assert not vr.ok
        assert any("requires deployment metadata" in e for e in vr.errors)

    def test_normalized_cost_accepts_tib_scanned(self):
        data = _minimal_bundle()
        data["normalized_cost"] = _normalized_cost_block(cost="1.25")
        data["normalized_cost"]["billing_unit"] = "tib_scanned"
        data["cost"] = {"total_usd": 1.25, "model": "estimated"}

        vr = ValidationResult("test")
        _validate_bundle(data, vr)

        assert vr.ok, vr.errors

    def test_normalized_cost_accepts_legacy_tb_scanned(self):
        data = _minimal_bundle()
        data["normalized_cost"] = _normalized_cost_block(cost="1.25")
        data["normalized_cost"]["billing_unit"] = "tb_scanned"
        data["cost"] = {"total_usd": 1.25, "model": "estimated"}

        vr = ValidationResult("test")
        _validate_bundle(data, vr)

        assert vr.ok, vr.errors

    def test_normalized_cost_rejects_unit_outside_vocabulary(self):
        data = _minimal_bundle()
        data["normalized_cost"] = _normalized_cost_block(cost="1.25")
        data["normalized_cost"]["billing_unit"] = "bogus_unit"
        data["cost"] = {"total_usd": 1.25, "model": "estimated"}

        vr = ValidationResult("test")
        _validate_bundle(data, vr)

        assert not vr.ok
        assert any("concrete billing_unit" in e for e in vr.errors)

    def test_estimated_cost_with_concrete_provenance_passes(self):
        data = _minimal_bundle()
        data["normalized_cost"] = _estimated_cost_block()

        vr = ValidationResult("test")
        _validate_bundle(data, vr)

        assert vr.ok, vr.errors

    def test_estimated_cost_rejects_unknown_billing_unit(self):
        data = _minimal_bundle()
        data["normalized_cost"] = _estimated_cost_block()
        data["normalized_cost"]["billing_unit"] = "unknown"

        vr = ValidationResult("test")
        _validate_bundle(data, vr)

        assert not vr.ok
        assert any("concrete billing_unit" in e for e in vr.errors)

    def test_estimated_cost_rejects_unknown_region(self):
        data = _minimal_bundle()
        data["normalized_cost"] = _estimated_cost_block()
        data["normalized_cost"]["pricing_region"] = "unknown"

        vr = ValidationResult("test")
        _validate_bundle(data, vr)

        assert not vr.ok
        assert any("concrete pricing_region" in e for e in vr.errors)

    def test_estimated_cost_requires_deployment_metadata(self):
        data = _minimal_bundle()
        data["normalized_cost"] = _estimated_cost_block()
        del data["normalized_cost"]["deployment"]

        vr = ValidationResult("test")
        _validate_bundle(data, vr)

        assert not vr.ok
        assert any("requires deployment metadata" in e for e in vr.errors)

    def test_estimated_cost_rejects_unavailability_reasons(self):
        data = _minimal_bundle()
        data["normalized_cost"] = _estimated_cost_block()
        data["normalized_cost"]["unavailability_reasons"] = ["normalized cost unavailable: x"]

        vr = ValidationResult("test")
        _validate_bundle(data, vr)

        assert not vr.ok
        assert any("must not include unavailability_reasons" in e for e in vr.errors)

    def test_estimate_metadata_without_estimated_status_fails(self):
        data = _minimal_bundle()
        data["normalized_cost"] = _estimated_cost_block()
        data["normalized_cost"]["cost_status"] = "unavailable"
        del data["normalized_cost"]["estimated_cost_usd"]

        vr = ValidationResult("test")
        _validate_bundle(data, vr)

        assert not vr.ok
        assert any("cost estimate fields require cost_status 'estimated'" in e for e in vr.errors)

    def test_whitespace_cost_string_fails(self):
        data = _minimal_bundle()
        data["normalized_cost"] = _estimated_cost_block()
        data["normalized_cost"]["billing_unit"] = "   "

        vr = ValidationResult("test")
        _validate_bundle(data, vr)

        assert not vr.ok
        assert any("billing_unit must be a non-empty string" in e for e in vr.errors)


def _estimated_cost_block() -> dict:
    return {
        "normalized_cost_usd": None,
        "cost_model_version": "2026.09",
        "cost_model_source": "benchbox.core.cost.pricing",
        "cost_scope": "compute_only",
        "cost_status": "estimated",
        "billing_unit": "credit",
        "pricing_region": "us-east-2",
        "deployment": {
            "cloud_provider": "aws",
            "cloud_region": "us-east-2",
            "warehouse_size": "X-Small",
        },
        "estimated_cost_usd": "0.000105",
        "cost_estimate_method": "sum of per-query median runtime hours × warehouse credits per hour × USD per credit",
        "cost_estimate_source": "https://www.snowflake.com/legal-files/CreditConsumptionTable.pdf",
        "cost_estimate_pricing_date": "2026-10-09",
        "cost_estimate_assumptions": ["Timing-derived reference scenario; not metered usage."],
    }


def _bundle_with_cache_control(receipt, platform_name="Snowflake", **compute_fields):
    data = _minimal_bundle()
    compute = dict(compute_fields)
    if receipt is not None:
        compute["cache_control"] = receipt
    data["platform"] = {"name": platform_name, "version": "9.0", "compute": compute}
    return data


class TestCacheControlGate:
    @pytest.mark.parametrize(
        ("run_type", "cache_hit", "refused"),
        [("measurement", True, True), ("measurement", False, False), ("warmup", True, False)],
    )
    def test_measured_cache_hits_are_refused_even_with_a_clean_receipt(self, run_type, cache_hit, refused):
        receipt = {"validated": True, "cache_disabled": True, "settings": {}, "warnings": [], "errors": []}
        data = _bundle_with_cache_control(receipt, "Redshift")
        data["queries"][0].update(run_type=run_type, platform_timing={"source": "history", "cache_hit": cache_hit})
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert any("served from the result cache" in error for error in vr.errors) is refused

    @staticmethod
    def _redshift_bundle(change=None, **row):
        receipt = {"validated": True, "cache_disabled": True, "settings": {}, "warnings": [], "errors": []}
        data = _bundle_with_cache_control(receipt, "Redshift")
        data["run"]["platform_timing"] = {"source": "redshift.sys_query_history", "definition": "includes_fetch"}
        for number, query in enumerate(data["queries"]):
            query["platform_timing"] = build_platform_timing(
                "redshift.sys_query_history",
                [StatementTiming(str(500 + number), platform_ms=5.0, cache_hit=False)],
                client_ms=100.0,
            )
        data["queries"][5].update(row)
        if change:
            change(data["queries"][5])
        return data

    @staticmethod
    def _id_findings(data, **options):
        vr = ValidationResult("test")
        _validate_bundle(data, vr, **options)
        return [e for e in vr.errors if "query ID" in e], [w for w in vr.warnings if "query ID" in w]

    @pytest.mark.parametrize("test_type", ["power", None])
    @pytest.mark.parametrize(
        "change",
        [
            pytest.param(
                lambda query: query.update(
                    platform_timing=unavailable_platform_timing(
                        "redshift.sys_query_history",
                        "platform history holds 0 runs of this statement but 1 were submitted",
                        [StatementTiming(None)],
                    )
                ),
                id="unmatched",
            ),
            pytest.param(lambda query: query.pop("platform_timing"), id="no-timing-record"),
            pytest.param(lambda query: query["platform_timing"].pop("requests"), id="no-requests"),
        ],
    )
    def test_redshift_query_without_a_trusted_id_is_refused_by_name(self, change, test_type):
        data = self._redshift_bundle(change, **({"test_type": test_type} if test_type else {}))
        errors, warnings = self._id_findings(data)
        assert len(errors) == 1 and "1 measured Redshift queries have no trusted query ID (Q6)" in errors[0]
        assert warnings == []
        assert self._id_findings(data, allow_partial_validation=True) == ([], [])

    @pytest.mark.parametrize(
        ("status", "statement", "client_ms", "trusted"),
        [
            ("valid", StatementTiming("505", platform_ms=5.0), 100.0, True),
            ("suspect", StatementTiming("505", platform_ms=5.0), 1.0, False),
            ("unavailable", StatementTiming("505"), 100.0, False),
        ],
    )
    def test_redshift_query_id_is_trusted_only_when_its_record_is_valid(self, status, statement, client_ms, trusted):
        timing = build_platform_timing("redshift.sys_query_history", [statement], client_ms=client_ms)
        assert (timing["status"], timing["requests"][0]["id"]) == (status, "505")
        assert status == "valid" or timing["reason"]
        data = self._redshift_bundle(lambda query: query.update(platform_timing=timing))
        errors, warnings = self._id_findings(data)
        assert [("(Q6)" in error) for error in errors] == ([] if trusted else [True])
        assert warnings == []
        assert self._id_findings(data, allow_partial_validation=True) == ([], [])

    @pytest.mark.parametrize("status", sorted(PLATFORM_TIMING_STATUSES) + ["unconfirmed", None])
    def test_no_other_status_makes_a_redshift_query_id_trusted(self, status):
        data = self._redshift_bundle(lambda query: query["platform_timing"].update(status=status, reason="recorded"))
        errors, _ = self._id_findings(data)
        assert bool(errors) is (status != "valid")

    def test_redshift_queries_with_ids_pass_and_other_platforms_need_none(self):
        assert self._id_findings(self._redshift_bundle()) == ([], [])
        assert self._id_findings(_bundle_with_cache_control(None, "Snowflake")) == ([], [])
        unmeasured = self._redshift_bundle(lambda query: query.pop("platform_timing"), run_type="warmup")
        assert self._id_findings(unmeasured) == ([], [])
        failed = self._redshift_bundle(lambda query: query.pop("platform_timing"), status="FAILED")
        assert self._id_findings(failed) == ([], [])

    @pytest.mark.parametrize(
        "row", [{"test_type": "throughput"}, {"test_type": "maintenance"}, {"recorded_skip": True}, {"writes": True}]
    )
    def test_redshift_rows_that_are_never_looked_up_only_warn(self, row):
        def drop_id(query):
            query.pop("platform_timing")
            if query.pop("recorded_skip", False):
                query["platform_timing"] = TimingContractMixin.capture_platform_timing(
                    SimpleNamespace(platform_timing_source="redshift.sys_query_history"),
                    None,
                    [RecordedRequest("query")],
                    client_ms=1.0,
                    is_throughput=True,
                )

        data = self._redshift_bundle(drop_id, **{key: value for key, value in row.items() if key != "writes"})
        if "writes" in row:
            data["benchmark"].update(id="write_primitives", name="Write Primitives")
        errors, warnings = self._id_findings(data)
        assert errors == []
        assert len(warnings) == 1
        assert "1 measured Redshift queries have no query ID" in warnings[0] and "does not look up" in warnings[0]
        assert self._id_findings(data, allow_partial_validation=True) == ([], [])

    @classmethod
    def _external_bundle(cls, *, table_mode="external", figures=None, cache_hit=False, platform_name="Redshift"):
        data = cls._redshift_bundle()
        data["platform"]["name"] = platform_name
        if table_mode:
            data["config"] = {**data.get("config", {}), "table_mode": table_mode}
        measured = dict.fromkeys(("external_scan_bytes", "external_scan_rows", "external_scan_files"), 0)
        for query in data["queries"]:
            query["platform_timing"]["requests"][0]["fields"] = dict(measured)
        timing = data["queries"][5]["platform_timing"]
        timing["cache_hit"] = cache_hit
        if figures is not None:
            timing["requests"][0]["fields"] = figures
        return data

    @staticmethod
    def _scan_findings(data, **options):
        vr = ValidationResult("test")
        _validate_bundle(data, vr, **options)
        return [m for m in vr.errors if "scan figures" in m], [m for m in vr.warnings if "scan figures" in m]

    @pytest.mark.parametrize(
        "figures",
        [
            pytest.param({}, id="old-bundle-without-scan-fields"),
            pytest.param(
                {"external_scan_bytes": None, "external_scan_rows": 1, "external_scan_files": 1}, id="no-bytes"
            ),
            pytest.param({"external_scan_bytes": 1, "external_scan_files": 1}, id="no-rows"),
            pytest.param({"external_scan_bytes": 1, "external_scan_rows": 1}, id="no-files"),
        ],
    )
    def test_external_redshift_query_without_scan_figures_is_refused(self, figures):
        data = self._external_bundle(figures=figures)
        data["queries"][5]["platform_timing"]["reason"] = "the history view had no rows"
        (message,), warnings = self._scan_findings(data)
        assert message.startswith("1 measured Redshift queries on external tables have no scan figures")
        assert "(Q6: the history view had no rows)" in message
        assert warnings == []
        assert self._scan_findings(data, allow_partial_validation=True) == ([], [])

    def test_a_malformed_timing_request_does_not_stop_the_scan_figure_check(self):
        data = self._external_bundle(figures={})
        data["queries"][5]["platform_timing"]["requests"].insert(0, "not an object")
        assert len(self._scan_findings(data)[0]) == 1

    @pytest.mark.parametrize(
        "options",
        [
            pytest.param({"figures": {}, "cache_hit": True}, id="only-cache-hits-lack-figures"),
            pytest.param({}, id="measured-zero"),
            pytest.param({"figures": {}, "table_mode": "native"}, id="native"),
            pytest.param({"figures": {}, "table_mode": None}, id="old-bundle-without-table-mode"),
            pytest.param({"figures": {}, "platform_name": "Snowflake"}, id="other-platform"),
        ],
    )
    def test_scan_figures_are_required_only_for_external_redshift_cache_misses(self, options):
        assert self._scan_findings(self._external_bundle(**options)) == ([], [])

    @pytest.mark.parametrize("exemption", [{"test_type": "throughput"}, {"test_type": "maintenance"}])
    def test_queries_without_a_history_lookup_need_no_scan_figures(self, exemption):
        data = self._external_bundle(figures={})
        data["queries"][5].update(exemption)
        assert self._scan_findings(data) == ([], [])

    @staticmethod
    def _cache_findings(data, **options):
        vr = ValidationResult("test")
        _validate_bundle(data, vr, **options)
        return (
            [e for e in vr.errors if "cache information" in e or "served from the result cache" in e],
            [w for w in vr.warnings if "cache information" in w],
        )

    @classmethod
    def _bundle_with_cache_hits(cls, platform_name, *values):
        data = cls._redshift_bundle()
        data["platform"]["name"] = platform_name
        for index, query in enumerate(data["queries"]):
            value = values[index % len(values)]
            query["platform_timing"].pop("cache_hit")
            if value is not None:
                query["platform_timing"]["cache_hit"] = value
        return data

    @pytest.mark.parametrize("platform_name", ["Redshift", "Snowflake", "Databricks"])
    @pytest.mark.parametrize(
        ("values", "hits", "missing"),
        [
            pytest.param([None], False, True, id="no-information"),
            pytest.param([False], False, False, id="not-cached"),
            pytest.param([True], True, False, id="cached"),
            pytest.param([True, False, None], True, True, id="mixed"),
        ],
    )
    def test_missing_cache_information_is_refused_on_redshift_and_warned_elsewhere(
        self, platform_name, values, hits, missing
    ):
        data = self._bundle_with_cache_hits(platform_name, *values)
        errors, warnings = self._cache_findings(data)
        refused = missing and platform_name == "Redshift"
        assert sum("served from the result cache" in e for e in errors) == hits
        assert sum("cache information" in e for e in errors) == refused
        assert len(warnings) == (missing and not refused)
        if missing:
            count = sum(values[index % len(values)] is None for index in range(len(data["queries"])))
            (message,) = warnings if warnings else [e for e in errors if "cache information" in e]
            assert message.startswith(f"{count} measured {platform_name} queries have no cache information")
            assert "platform_timing.cache_hit" in message
            assert ("rerun" in message.lower()) is True
        assert self._cache_findings(data, allow_partial_validation=True) == ([], [])

    @pytest.mark.parametrize(
        ("platform_name", "source"),
        [
            ("Redshift", "redshift.sys_query_history"),
            ("Snowflake", "snowflake.query_history"),
            ("Databricks", "databricks.query_history_api"),
        ],
    )
    def test_query_with_cache_information_for_only_some_requests_is_reported(self, platform_name, source):
        data = self._bundle_with_cache_hits(platform_name, False)
        data["queries"][5]["platform_timing"] = build_platform_timing(
            source,
            [
                StatementTiming("900", platform_ms=2.0, cache_hit=False),
                StatementTiming("901", platform_ms=2.0, cache_hit=None),
            ],
            client_ms=100.0,
        )
        errors, warnings = self._cache_findings(data)
        (message,) = errors + warnings
        assert message.startswith(f"1 measured {platform_name} queries have no cache information")
        assert bool(errors) is (platform_name == "Redshift")

    @pytest.mark.parametrize("other", [False, None])
    @pytest.mark.parametrize("platform_name", ["Redshift", "Snowflake", "Databricks"])
    def test_query_with_a_cache_hit_on_any_request_is_refused(self, platform_name, other):
        data = self._bundle_with_cache_hits(platform_name, False)
        data["queries"][5]["platform_timing"] = build_platform_timing(
            "redshift.sys_query_history",
            [
                StatementTiming("900", platform_ms=2.0, cache_hit=other),
                StatementTiming("901", platform_ms=2.0, cache_hit=True),
            ],
            client_ms=100.0,
        )
        errors, warnings = self._cache_findings(data)
        (message,) = errors
        assert message.startswith("1 measured queries were served from the result cache (Q6)")
        assert warnings == []

    @pytest.mark.parametrize("platform_name", ["Redshift", "Snowflake", "Databricks"])
    def test_one_iteration_or_stream_without_cache_information_is_reported(self, platform_name):
        data = self._bundle_with_cache_hits(platform_name, False)
        repeated = json.loads(json.dumps(data["queries"][5]))
        repeated.update(iter=2, stream=1)
        repeated["platform_timing"].pop("cache_hit")
        data["queries"].append(repeated)
        errors, warnings = self._cache_findings(data)
        (message,) = errors + warnings
        assert message.startswith(f"1 measured {platform_name} queries have no cache information")

    @pytest.mark.parametrize("platform_name", ["Redshift", "Snowflake", "Databricks"])
    @pytest.mark.parametrize("value", ["false", 0])
    def test_cache_hit_that_is_not_a_boolean_counts_as_missing(self, platform_name, value):
        errors, warnings = self._cache_findings(self._bundle_with_cache_hits(platform_name, value))
        (message,) = errors + warnings
        assert "no cache information" in message

    @pytest.mark.parametrize("platform_name", ["BigQuery", "DuckDB"])
    def test_other_platforms_need_no_cache_information(self, platform_name):
        assert self._cache_findings(self._bundle_with_cache_hits(platform_name, None)) == ([], [])

    def test_redshift_query_without_a_trusted_id_is_named_once(self):
        data = self._redshift_bundle(lambda query: query.pop("platform_timing"))
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert [e for e in vr.errors if "(Q6)" in e] == [e for e in vr.errors if "query ID" in e]
        assert self._cache_findings(data) == ([], [])

    @pytest.mark.parametrize("platform_name", ["Redshift", "Snowflake", "Databricks"])
    @pytest.mark.parametrize(
        "row",
        [
            {"test_type": "throughput"},
            {"test_type": "maintenance"},
            {"skip_reason": True},
            {"writes": True},
            {"status": "FAILED"},
            {"run_type": "warmup"},
        ],
    )
    def test_rows_that_cannot_carry_cache_information_are_exempt(self, platform_name, row):
        data = self._redshift_bundle()
        data["platform"]["name"] = platform_name
        query = data["queries"][5]
        query["platform_timing"].pop("cache_hit")
        if "writes" in row:
            data["benchmark"].update(id="write_primitives", name="Write Primitives")
        elif "skip_reason" in row:
            query["platform_timing"]["reason"] = THROUGHPUT_LOOKUP_SKIPPED
        else:
            query.update(row)
        assert self._cache_findings(data) == ([], [])

    @pytest.mark.parametrize("platform_name", ["snowflake", "databricks"])
    def test_published_result_without_cache_information_only_warns(self, platform_name):
        corpus = Path(__file__).resolve().parents[3] / "results-data" / "bundles"
        (bundle,) = [
            path for path in corpus.glob(f"tpch_sf1_{platform_name}_sql_*.json") if not path.stem.endswith(".manifest")
        ]
        (result,) = bundle_module.validate_bundles([bundle])
        assert not any("cache information" in e for e in result.errors)
        assert sum("cache information" in w for w in result.warnings) == 1

    def test_absent_receipt_grandfathered(self):
        vr = ValidationResult("test")
        _validate_bundle(_bundle_with_cache_control(None), vr)
        assert vr.ok, vr.errors

    def test_confirmed_disabled_passes(self):
        receipt = {"validated": True, "cache_disabled": True, "settings": {}, "warnings": [], "errors": []}
        vr = ValidationResult("test")
        _validate_bundle(_bundle_with_cache_control(receipt), vr)
        assert vr.ok, vr.errors

    def test_unconfirmed_receipt_refused(self):
        receipt = {"validated": False, "cache_disabled": False, "settings": {}, "warnings": [], "errors": ["boom"]}
        vr = ValidationResult("test")
        _validate_bundle(_bundle_with_cache_control(receipt), vr)
        assert not vr.ok
        assert any("unconfirmed" in e for e in vr.errors)

    def test_confirmed_enabled_refused(self):
        receipt = {"validated": True, "cache_disabled": False, "settings": {}, "warnings": [], "errors": []}
        vr = ValidationResult("test")
        _validate_bundle(_bundle_with_cache_control(receipt), vr)
        assert not vr.ok
        assert any("cache is enabled" in e for e in vr.errors)

    def test_malformed_receipt_refused(self):
        vr = ValidationResult("test")
        _validate_bundle(_bundle_with_cache_control("disabled"), vr)
        assert not vr.ok
        assert any("must be an object" in e for e in vr.errors)

    def test_mirror_lane_exempt(self):
        receipt = {"validated": True, "cache_disabled": False, "settings": {}, "warnings": [], "errors": []}
        data = _bundle_with_cache_control(receipt)
        data["summary"]["validation"] = "partial"
        vr = ValidationResult("test")
        _validate_bundle(data, vr, allow_partial_validation=True)
        assert vr.ok, vr.errors

    def test_absent_receipt_with_declared_enabled_cache_refused(self):
        for platform_name in ("Snowflake", "Redshift", "Databricks"):
            vr = ValidationResult("test")
            data = _bundle_with_cache_control(None, platform_name=platform_name, result_cache_enabled=True)
            _validate_bundle(data, vr)
            assert not vr.ok, platform_name
            assert any("without a cache_control receipt" in e for e in vr.errors), vr.errors

    def test_absent_receipt_with_declared_disabled_cache_grandfathered(self):
        vr = ValidationResult("test")
        data = _bundle_with_cache_control(None, result_cache_enabled=False)
        _validate_bundle(data, vr)
        assert vr.ok, vr.errors

    def test_absent_receipt_with_enabled_cache_grandfathered_without_receipt_machinery(self):
        vr = ValidationResult("test")
        data = _bundle_with_cache_control(None, platform_name="DuckDB", result_cache_enabled=True)
        _validate_bundle(data, vr)
        assert vr.ok, vr.errors

    def test_absent_receipt_with_enabled_cache_exempt_in_mirror_lane(self):
        vr = ValidationResult("test")
        data = _bundle_with_cache_control(None, result_cache_enabled=True)
        data["summary"]["validation"] = "partial"
        _validate_bundle(data, vr, allow_partial_validation=True)
        assert vr.ok, vr.errors

    def test_explicit_enabled_cache_receipt_refused(self):
        from benchbox.platforms.cloud_shared import explicit_cache_enabled_receipt

        receipt = explicit_cache_enabled_receipt("USE_CACHED_RESULT", "TRUE")
        vr = ValidationResult("test")
        _validate_bundle(_bundle_with_cache_control(receipt), vr)
        assert not vr.ok
        assert any("cache is enabled" in e for e in vr.errors)


def _bundle_with_rows(row_values, rows_loaded=866602):
    data = _minimal_bundle()
    data["queries"] = [
        {"id": f"Q{i}", "ms": 100, "status": "SUCCESS", "rows": value} for i, value in enumerate(row_values)
    ]
    data["summary"]["queries"] = {"total": len(row_values), "passed": len(row_values), "failed": 0}
    if rows_loaded is None:
        data["summary"].pop("data", None)
    else:
        data["summary"]["data"] = {"rows_loaded": rows_loaded}
    return data


class TestEmptyResultRows:
    def test_all_empty_against_loaded_data_warns(self):
        vr = ValidationResult("test")
        _validate_bundle(_bundle_with_rows([0, 0]), vr, allow_partial_validation=True)
        assert vr.ok, vr.errors
        assert any("result-rows-empty" in w for w in vr.warnings)

    @pytest.mark.parametrize("benchmark_id", ["write_primitives", "transaction_primitives"])
    def test_rowless_dml_benchmarks_do_not_warn(self, benchmark_id):
        data = _bundle_with_rows([0, 0])
        data["benchmark"]["id"] = benchmark_id
        vr = ValidationResult("test")
        _validate_bundle(data, vr, allow_partial_validation=True)
        assert not any("result-rows-empty" in w for w in vr.warnings)

    def test_read_benchmark_with_empty_rows_still_warns(self):
        data = _bundle_with_rows([0, 0])
        data["benchmark"]["id"] = "read_primitives"
        vr = ValidationResult("test")
        _validate_bundle(data, vr, allow_partial_validation=True)
        assert any("result-rows-empty" in w for w in vr.warnings)

    def test_missing_rows_with_unreported_volume_warns(self):
        data = _bundle_with_rows([0, 0], rows_loaded=None)
        for q in data["queries"]:
            q.pop("rows")
        vr = ValidationResult("test")
        _validate_bundle(data, vr, allow_partial_validation=True)
        assert vr.ok, vr.errors
        assert any("result-rows-empty" in w and "unreported" in w for w in vr.warnings)

    def test_mixed_zero_and_nonzero_is_silent(self):
        vr = ValidationResult("test")
        _validate_bundle(_bundle_with_rows([0, 41]), vr, allow_partial_validation=True)
        assert vr.ok, vr.errors
        assert not any("result-rows-empty" in w for w in vr.warnings)

    def test_zero_loaded_volume_excuses_empty_results(self):
        vr = ValidationResult("test")
        _validate_bundle(_bundle_with_rows([0, 0], rows_loaded=0), vr, allow_partial_validation=True)
        assert vr.ok, vr.errors
        assert not any("result-rows-empty" in w for w in vr.warnings)

    def test_no_success_rows_is_silent(self):
        data = _bundle_with_rows([0, 0])
        for q in data["queries"]:
            q["status"] = "FAILED"
        data["summary"]["validation"] = "failed"
        data["summary"]["queries"] = {"total": 2, "passed": 0, "failed": 2}
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert not any("result-rows-empty" in w for w in vr.warnings)

    def test_padded_run_type_still_counts_as_measurement(self):
        data = _bundle_with_rows([0, 0])
        for q in data["queries"]:
            q["run_type"] = "measurement "
        vr = ValidationResult("test")
        _validate_bundle(data, vr, allow_partial_validation=True)
        assert vr.ok, vr.errors
        assert any("result-rows-empty" in w for w in vr.warnings)


def _timing_bundle(
    per_query_ms,
    *,
    benchmark="tpch",
    platform="Snowflake",
    scale_factor=1.0,
    geomean_ms=None,
    rows_loaded=866602,
    validation="passed",
):
    queries = []
    for qid, ms in per_query_ms.items():
        for sample in ms if isinstance(ms, list) else [ms]:
            queries.append({"id": qid, "ms": sample, "status": "SUCCESS", **_passed_row_count()})
    total = len(queries)
    timing = {"total_ms": sum(q["ms"] for q in queries)}
    if geomean_ms is not None:
        timing["geometric_mean_ms"] = geomean_ms
    summary = {"validation": validation, "queries": {"total": total, "passed": total, "failed": 0}}
    if timing:
        summary["timing"] = timing
    if rows_loaded is not None:
        summary["data"] = {"rows_loaded": rows_loaded}
    return {
        "version": "2.2",
        "run": {"id": "timing-test", "timestamp": "2026-09-19T00:00:00", "total_duration_ms": 60000},
        "benchmark": {"id": benchmark, "name": benchmark, "scale_factor": scale_factor},
        "platform": {"name": platform, "version": "1.0"},
        "summary": summary,
        "phases": {
            "validation": {"status": "PASSED" if validation == "passed" else "PARTIAL"},
            "power_test": {"status": "COMPLETED"},
        },
        "queries": queries,
    }


def _flat_queries(base=4500.0, spread=60.0, count=22):
    return {f"Q{i}": base + (i % 5) * spread / 4 for i in range(1, count + 1)}


def _varied_queries(count=22):
    return {f"Q{i}": 200.0 * i for i in range(1, count + 1)}


class TestTimingPlateau:
    def test_flat_heterogeneous_run_warns_but_passes(self):
        vr = ValidationResult("test")
        _validate_bundle(_timing_bundle(_flat_queries()), vr)
        assert vr.ok, vr.errors
        assert any("timing-plateau" in w for w in vr.warnings)

    def test_varied_run_is_silent(self):
        vr = ValidationResult("test")
        _validate_bundle(_timing_bundle(_varied_queries()), vr)
        assert vr.ok, vr.errors
        assert not any("timing-plateau" in w for w in vr.warnings)

    def test_fast_flat_run_is_silent(self):
        vr = ValidationResult("test")
        _validate_bundle(_timing_bundle({f"Q{i}": 5.0 + (i % 4) for i in range(1, 23)}), vr)
        assert vr.ok, vr.errors
        assert not any("timing-plateau" in w for w in vr.warnings)
        assert "timing-plateau" not in vr.override_required

    def test_subsecond_peak_stays_silent(self):
        vr = ValidationResult("test")
        _validate_bundle(_timing_bundle(_flat_queries(base=900.0, spread=60.0)), vr)
        assert vr.ok, vr.errors
        assert not any("timing-plateau" in w for w in vr.warnings)

    def test_plateau_at_or_above_absolute_floor_still_warns(self):
        vr = ValidationResult("test")
        _validate_bundle(_timing_bundle(_flat_queries(base=1100.0, spread=60.0)), vr)
        assert vr.ok, vr.errors
        assert any("timing-plateau" in w for w in vr.warnings)

    def test_uniform_benchmark_is_out_of_scope(self):
        vr = ValidationResult("test")
        _validate_bundle(_timing_bundle(_flat_queries(), benchmark="read_primitives"), vr)
        assert vr.ok, vr.errors
        assert not any("timing-plateau" in w for w in vr.warnings)

    def test_few_distinct_queries_unevaluable(self):
        vr = ValidationResult("test")
        _validate_bundle(_timing_bundle({"Q1": 4400.0, "Q2": 4450.0}), vr, allow_partial_validation=True)
        assert vr.ok, vr.errors
        assert not any("timing-plateau" in w for w in vr.warnings)

    def test_all_zero_timings_have_no_plateau_warning(self):
        data = _timing_bundle({f"Q{i}": 0.0 for i in range(1, 23)})
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert not vr.ok
        assert not any("timing-plateau" in w for w in vr.warnings)

    def test_sub_millisecond_rows_are_timer_noise_not_evidence(self):
        data = _timing_bundle({f"Q{i}": 0.5 for i in range(1, 23)})
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert not any("timing-plateau" in w for w in vr.warnings)

    def test_case_variant_benchmark_id_still_gated(self):
        data = _timing_bundle({f"Q{i}": 4510.0 + (i % 5) * 7.0 for i in range(1, 23)}, benchmark="TPCH")
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert any("timing-plateau" in w for w in vr.warnings)


class TestSmallScaleFloor:
    def test_slow_floor_on_tiny_data_warns(self):
        vr = ValidationResult("test")
        _validate_bundle(
            _timing_bundle(_flat_queries(base=4400.0), scale_factor=0.1), vr, allow_partial_validation=True
        )
        assert vr.ok, vr.errors
        assert any("small-scale-floor" in w for w in vr.warnings)

    def test_fast_floor_is_silent(self):
        vr = ValidationResult("test")
        _validate_bundle(_timing_bundle(_varied_queries(), rows_loaded=866602), vr)
        assert vr.ok, vr.errors
        assert not any("small-scale-floor" in w for w in vr.warnings)

    def test_large_scale_is_out_of_scope(self):
        vr = ValidationResult("test")
        _validate_bundle(_timing_bundle(_flat_queries(base=4400.0), scale_factor=1.0), vr)
        assert vr.ok, vr.errors
        assert not any("small-scale-floor" in w for w in vr.warnings)

    def test_large_row_counts_excuse_a_slow_floor(self):
        vr = ValidationResult("test")
        _validate_bundle(_timing_bundle(_flat_queries(base=4400.0), rows_loaded=60_000_000), vr)
        assert vr.ok, vr.errors
        assert not any("small-scale-floor" in w for w in vr.warnings)

    def test_missing_rows_never_silently_passes(self):
        vr = ValidationResult("test")
        _validate_bundle(
            _timing_bundle(_flat_queries(base=4400.0), scale_factor=0.1, rows_loaded=None),
            vr,
            allow_partial_validation=True,
        )
        assert vr.ok, vr.errors
        assert any("small-scale-floor" in w and "unreported" in w for w in vr.warnings)

    def test_nonfinite_rows_loaded_is_unreported_not_fatal(self):
        for bad_rows in (float("inf"), float("-inf"), float("nan")):
            vr = ValidationResult("test")
            _validate_bundle(
                _timing_bundle(_flat_queries(base=4400.0), scale_factor=0.1, rows_loaded=bad_rows),
                vr,
                allow_partial_validation=True,
            )
            assert vr.ok, vr.errors
            assert any("small-scale-floor" in w and "unreported" in w for w in vr.warnings)

    def test_json_overflow_rows_loaded_does_not_abort_multibundle(self, tmp_path):
        good = _write_timing_bundle(tmp_path, "good.json", _varied_queries(), platform="Snowflake")
        bad_bundle = _timing_bundle(_flat_queries(base=4400.0), platform="Snowflake", rows_loaded=866602)
        text = json.dumps(bad_bundle).replace('"rows_loaded": 866602', '"rows_loaded": 1e309')
        assert "1e309" in text
        bad = tmp_path / "bad.json"
        bad.write_text(text, encoding="utf-8")
        results = validate_bundles([bad, good])
        assert len(results) == 2
        assert all(vr.ok for vr in results)


def _write_timing_bundle(tmp_path, name, per_query_ms, **kwargs):
    path = tmp_path / name
    path.write_text(json.dumps(_timing_bundle(per_query_ms, **kwargs)), encoding="utf-8")
    return path


class TestScaleInvariance:
    def test_flat_scales_warn_on_both_bundles(self, tmp_path):
        lo = _write_timing_bundle(
            tmp_path,
            "lo.json",
            _flat_queries(base=4500.0),
            scale_factor=0.1,
            geomean_ms=4531.0,
            platform="Snowflake",
        )
        hi = _write_timing_bundle(
            tmp_path,
            "hi.json",
            _flat_queries(base=4900.0),
            scale_factor=10.0,
            geomean_ms=4967.0,
            platform="Snowflake",
            rows_loaded=86_586_082,
        )
        results = validate_bundles([lo, hi], allow_partial_validation=True)
        assert all(vr.ok for vr in results)
        assert all(any("scale-invariant" in w for w in vr.warnings) for vr in results)

    def test_warning_reports_actual_scale_span(self, tmp_path):
        lo = _write_timing_bundle(
            tmp_path,
            "lo.json",
            _flat_queries(base=4500.0),
            scale_factor=0.1,
            geomean_ms=4531.0,
            platform="Snowflake",
        )
        hi = _write_timing_bundle(
            tmp_path,
            "hi.json",
            _flat_queries(base=4900.0),
            scale_factor=10.0,
            geomean_ms=4967.0,
            platform="Snowflake",
            rows_loaded=86_586_082,
        )
        results = validate_bundles([lo, hi])
        warned = [w for vr in results for w in vr.warnings if "scale-invariant" in w]
        assert warned
        assert all("grows 100x in scale" in w for w in warned)

    def test_single_scale_is_silent(self, tmp_path):
        (ofar,) = validate_bundles([_write_timing_bundle(tmp_path, "only.json", _flat_queries(), platform="Snowflake")])
        assert ofar.ok, ofar.errors
        assert not any("scale-invariant" in w for w in ofar.warnings)

    def test_growing_timings_are_silent(self, tmp_path):
        lo = _write_timing_bundle(
            tmp_path,
            "lo.json",
            _flat_queries(base=400.0),
            scale_factor=0.1,
            geomean_ms=400.0,
            platform="Snowflake",
        )
        hi = _write_timing_bundle(
            tmp_path,
            "hi.json",
            _flat_queries(base=4000.0),
            scale_factor=10.0,
            geomean_ms=4000.0,
            platform="Snowflake",
            rows_loaded=86_586_082,
        )
        results = validate_bundles([lo, hi], allow_partial_validation=True)
        assert all(vr.ok for vr in results)
        assert not any("scale-invariant" in w for vr in results for w in vr.warnings)

    def test_micro_benchmark_flat_scales_are_expected_not_suspicious(self, tmp_path):
        lo = _write_timing_bundle(
            tmp_path,
            "lo.json",
            _flat_queries(base=4500.0),
            benchmark="read_primitives",
            scale_factor=0.1,
            geomean_ms=4531.0,
            platform="Snowflake",
        )
        hi = _write_timing_bundle(
            tmp_path,
            "hi.json",
            _flat_queries(base=4900.0),
            benchmark="read_primitives",
            scale_factor=10.0,
            geomean_ms=4967.0,
            platform="Snowflake",
            rows_loaded=86_586_082,
        )
        results = validate_bundles([lo, hi])
        assert all(vr.ok for vr in results)
        assert not any("scale-invariant" in w for vr in results for w in vr.warnings)

    def test_missing_geomean_is_disclosed_not_silently_averaged(self, tmp_path):
        lo = _write_timing_bundle(
            tmp_path,
            "lo.json",
            _flat_queries(base=4500.0),
            scale_factor=0.1,
            geomean_ms=None,
            platform="Snowflake",
        )
        hi = _write_timing_bundle(
            tmp_path,
            "hi.json",
            _flat_queries(base=4900.0),
            scale_factor=10.0,
            geomean_ms=4967.0,
            platform="Snowflake",
            rows_loaded=86_586_082,
        )
        results = validate_bundles([lo, hi], allow_partial_validation=True)
        assert all(vr.ok for vr in results)
        warned = [w for vr in results for w in vr.warnings if "scale-invariant" in w]
        assert warned
        assert all("geomean unevaluable" in w for w in warned)

    def test_partial_bundles_do_not_distort(self, tmp_path):
        lo = _write_timing_bundle(
            tmp_path,
            "lo.json",
            _flat_queries(base=4500.0),
            scale_factor=0.1,
            geomean_ms=4531.0,
            platform="Snowflake",
        )
        hi = _write_timing_bundle(
            tmp_path,
            "hi.json",
            _flat_queries(base=4900.0),
            scale_factor=10.0,
            geomean_ms=4967.0,
            platform="Snowflake",
            rows_loaded=86_586_082,
            validation="partial",
        )
        results = validate_bundles([lo, hi], allow_partial_validation=True)
        assert all(vr.ok for vr in results)
        assert not any("scale-invariant" in w for vr in results for w in vr.warnings)


class TestFloorOutlier:
    def _peer_set(self, tmp_path, floors, platforms=None):
        paths = []
        for i, floor in enumerate(floors):
            paths.append(
                _write_timing_bundle(
                    tmp_path,
                    f"p{i}.json",
                    {"Q1": floor, "Q2": floor + 500, "Q3": floor + 1000},
                    scale_factor=1.0,
                    geomean_ms=floor + 500,
                    platform=f"Engine{i}" if platforms is None else platforms[i],
                    rows_loaded=8_661_245,
                )
            )
        return validate_bundles(paths, allow_partial_validation=True)

    def test_slow_peer_warns_informationally(self, tmp_path):
        slow, mid, fast = self._peer_set(tmp_path, [4500.0, 350.0, 300.0])
        assert slow.ok and mid.ok and fast.ok
        assert any("floor-outlier" in w for w in slow.warnings)
        assert not any("floor-outlier" in w for w in mid.warnings)
        assert not any("floor-outlier" in w for w in fast.warnings)

    def test_pair_without_peers_is_silent(self, tmp_path):
        first, second = self._peer_set(tmp_path, [4500.0, 300.0])
        assert first.ok and second.ok
        assert not any("floor-outlier" in w for vr in (first, second) for w in vr.warnings)

    def test_same_platform_reruns_are_not_peers(self, tmp_path):
        results = self._peer_set(tmp_path, [4500.0, 350.0, 300.0], platforms=["SameEngine"] * 3)
        assert all(vr.ok for vr in results)
        assert not any("floor-outlier" in w for vr in results for w in vr.warnings)

    def test_own_platform_rerun_does_not_dilute_peers(self, tmp_path):
        slow, _mid, _fast, rerun = self._peer_set(
            tmp_path,
            [4500.0, 350.0, 300.0, 360.0],
            platforms=["SlowEngine", "EngineB", "EngineC", "SlowEngine"],
        )
        assert all(vr.ok for vr in (slow, rerun))
        assert any("floor-outlier" in w for w in slow.warnings)
        assert not any("floor-outlier" in w for w in rerun.warnings)


class TestSubmissionDeterministicGates:
    def test_unofficial_compliance_refused_in_community_mode(self):
        for compliance in ("unofficial_nonstandard", "unofficial_subscale"):
            data = _minimal_bundle()
            data["benchmark"]["compliance_class"] = compliance
            data["benchmark"]["scale_factor"] = 0.01
            vr = ValidationResult("test")
            _validate_bundle(data, vr)
            assert not vr.ok
            assert any("not accepted for public submissions" in e for e in vr.errors)

    @pytest.mark.parametrize("benchmark_id", ["tsbs-devops"])
    def test_unregistered_scale_is_undetermined(self, benchmark_id):
        data = _minimal_bundle()
        data["benchmark"]["id"] = benchmark_id
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert any("undetermined: missing scale_registry_entry" in error for error in vr.errors)

    def test_started_throughput_without_stream_evidence_is_undetermined(self):
        data = _minimal_bundle()
        data["phases"]["power_test"]["refresh_functions"] = [{"status": "SUCCESS"}, {"status": "SUCCESS"}]
        data["phases"]["throughput_test"] = {
            "status": "IN_PROGRESS",
            "refresh_stream": {"status": "COMPLETED", "pairs": [{"status": "SUCCESS"}]},
        }
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert any("undetermined: missing streams" in error for error in vr.errors)

    @pytest.mark.parametrize("benchmark_id", ["TPC-H", "tpc_h"])
    def test_tpc_alias_does_not_skip_query_coverage(self, benchmark_id):
        data = _minimal_bundle()
        data["benchmark"]["id"] = benchmark_id
        data["queries"] = data["queries"][:21]
        data["summary"]["queries"] = {"total": 21, "passed": 21, "failed": 0}
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert any("canonical queries" in error for error in vr.errors)
        assert not any("Unknown benchmark id" in warning for warning in vr.warnings)

    @pytest.mark.parametrize("benchmark_id", ["TPC-H", "tpc_h", "TPC-DS", "tpc_ds"])
    def test_tpc_alias_does_not_skip_combined_evidence(self, benchmark_id):
        data = _minimal_bundle()
        data["benchmark"]["id"] = benchmark_id
        assert bundle_module.COMBINED_THROUGHPUT_NOT_CLEAN in bundle_module.combined_evidence_defects(data)

    def test_official_compliance_passes(self):
        data = _minimal_bundle()
        data["benchmark"]["compliance_class"] = "official"
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert vr.ok, vr.errors

    def test_absent_compliance_class_grandfathered(self):
        data = _minimal_bundle()
        assert "compliance_class" not in data["benchmark"]
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert vr.ok, vr.errors

    def test_unofficial_compliance_allowed_on_mirror_lane(self):
        data = _minimal_bundle()
        data["benchmark"]["compliance_class"] = "unofficial_subscale"
        data["benchmark"]["scale_factor"] = 0.01
        vr = ValidationResult("test")
        _validate_bundle(data, vr, allow_partial_validation=True)
        assert vr.ok, vr.errors

    @pytest.mark.parametrize("claimed", ["official", None])
    def test_gateway_routed_bundle_is_refused_even_when_it_claims_official(self, claimed):
        data = _minimal_bundle()
        if claimed is not None:
            data["benchmark"]["compliance_class"] = claimed
        data["platform"]["gateway"] = {"name": "espresso", "routed": True}
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert not vr.ok
        assert any("gateway_routed" in e for e in vr.errors)

    def test_gateway_routed_bundle_is_allowed_on_mirror_lane(self):
        data = _minimal_bundle()
        data["benchmark"]["compliance_class"] = "official"
        data["platform"]["gateway"] = {"name": "espresso", "routed": True}
        data["normalized_cost"] = _normalized_cost_block(cost=None, status="not_comparable_gateway")
        vr = ValidationResult("test")
        _validate_bundle(data, vr, allow_partial_validation=True)
        assert vr.ok, vr.errors

    def test_unrouted_gateway_block_does_not_change_official_bundle(self):
        data = _minimal_bundle()
        data["benchmark"]["compliance_class"] = "official"
        data["platform"]["gateway"] = {"name": "espresso", "routed": False}
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert vr.ok, vr.errors

    def test_short_query_coverage_refused_in_community_mode(self):
        data = _minimal_bundle()
        data["queries"] = [{"id": f"Q{i}", "ms": 100, "status": "SUCCESS"} for i in range(1, 6)]
        data["summary"]["queries"] = {"total": 5, "passed": 5, "failed": 0}
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert not vr.ok
        assert any("canonical queries" in e for e in vr.errors)

    def test_full_query_coverage_passes(self):
        vr = ValidationResult("test")
        _validate_bundle(_minimal_bundle(), vr)
        assert vr.ok, vr.errors

    def test_short_coverage_allowed_on_mirror_lane(self):
        data = _minimal_bundle()
        data["summary"]["validation"] = "partial"
        data["summary"]["queries"] = {"total": 5, "passed": 5, "failed": 0}
        data["queries"] = [{"id": f"Q{i}", "ms": 100, "status": "SUCCESS"} for i in range(1, 6)]
        vr = ValidationResult("test")
        _validate_bundle(data, vr, allow_partial_validation=True)
        assert vr.ok, vr.errors

    def test_unknown_benchmark_has_no_canonical_coverage_check(self):
        data = _minimal_bundle()
        data["benchmark"]["id"] = "some_new_benchmark"
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert vr.errors == ["result admission is undetermined: missing scale_registry_entry"]

    def test_case_variant_benchmark_id_still_gated(self):
        for bm_id in ("TPCH", "tpch ", " Tpch"):
            data = _minimal_bundle()
            data["benchmark"]["id"] = bm_id
            data["queries"] = [{"id": f"Q{i}", "ms": 100, "status": "SUCCESS"} for i in range(1, 6)]
            data["summary"]["queries"] = {"total": 5, "passed": 5, "failed": 0}
            vr = ValidationResult("test")
            _validate_bundle(data, vr)
            assert not vr.ok
            assert any("canonical queries" in e for e in vr.errors)

    def test_non_string_query_ids_do_not_count_toward_coverage(self):
        data = _minimal_bundle()
        data["queries"] = [{"id": i, "ms": 100, "status": "SUCCESS"} for i in range(1, 23)]
        data["summary"]["queries"] = {"total": 22, "passed": 22, "failed": 0}
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert not vr.ok
        assert any("non-string or blank id" in e for e in vr.errors)

    def test_non_official_compliance_refused_in_community_mode(self):
        for compliance in ("unofficial", "Official", "official ", 123, True):
            data = _minimal_bundle()
            data["benchmark"]["compliance_class"] = compliance
            vr = ValidationResult("test")
            _validate_bundle(data, vr)
            assert not vr.ok, compliance
            assert any("compliance_class" in e for e in vr.errors)

    def test_canonical_counts_match_explorer_transformer(self):
        from _project.scripts.explorer_pipeline.transformer import (
            _KNOWN_LOGICAL_QUERY_COUNTS,
        )
        from benchbox.validation.bundle import CANONICAL_LOGICAL_QUERY_COUNTS

        assert CANONICAL_LOGICAL_QUERY_COUNTS == _KNOWN_LOGICAL_QUERY_COUNTS

    def test_matching_cardinality_with_wrong_ids_is_refused(self):
        data = _minimal_bundle()
        data["queries"] = [{"id": f"FAKE{i}", "ms": 100, "status": "SUCCESS"} for i in range(22)]
        data["summary"]["queries"] = {"total": 22, "passed": 22, "failed": 0}
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert not vr.ok
        assert any("covers 0 of 22 canonical queries" in e for e in vr.errors)
        assert any("missing:" in e for e in vr.errors)

    def test_canonical_membership_accepts_producer_id_variants(self):
        variants = [f"Q{i}" for i in range(1, 8)] + [str(i) for i in range(8, 15)]
        variants += [f"query_{i}" for i in range(15, 20)] + [f"  q{i} " for i in range(20, 23)]
        data = _minimal_bundle()
        data["queries"] = [{"id": v, "ms": 100, "status": "SUCCESS"} for v in variants]
        data["summary"]["queries"] = {"total": 22, "passed": 22, "failed": 0}
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert vr.ok, vr.errors

    def test_canonical_membership_allows_extra_ids(self):
        data = _minimal_bundle()
        data["queries"].append({"id": "EXTRA", "ms": 100, "status": "SUCCESS", **_passed_row_count()})
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert vr.ok, vr.errors

    class TestThroughputStreamCompleteness:
        def _bundle(self, stream_ids, queries_by_stream, benchmark="tpch", status="COMPLETED"):
            return _with_measurement_row_count_evidence(
                {
                    "summary": {"validation": "passed"},
                    "benchmark": {"id": benchmark},
                    "phases": {
                        "throughput_test": {
                            "status": status,
                            "stream_results": [{"stream_id": sid, "success": True} for sid in stream_ids],
                        }
                    },
                    "queries": [
                        {"id": qid, "status": "SUCCESS", "run_type": "measurement", "ms": 100, "stream": sid}
                        for sid, qids in queries_by_stream.items()
                        for qid in qids
                    ],
                }
            )

        def _full_tpch(self):
            return [f"Q{i}" for i in range(1, 23)]

        def test_contiguous_streams_with_full_coverage_pass(self):
            full = self._full_tpch()
            data = self._bundle([1, 2], {1: full, 2: full})
            vr = ValidationResult("test")
            _validate_execution_consistency(data, vr)
            assert vr.ok, vr.errors

        @pytest.mark.parametrize("benchmark_id", ["TPC-H", "tpc_h"])
        def test_tpc_alias_does_not_skip_stream_coverage(self, benchmark_id):
            data = self._bundle([1, 2], {1: self._full_tpch(), 2: self._full_tpch()[:21]}, benchmark=benchmark_id)
            vr = ValidationResult("test")
            _validate_execution_consistency(data, vr)
            assert any("throughput stream 2 covers 21 of 22" in error for error in vr.errors)

        def test_non_contiguous_stream_ids_rejected(self):
            full = self._full_tpch()
            data = self._bundle([1, 3], {1: full, 3: full})
            vr = ValidationResult("test")
            _validate_execution_consistency(data, vr)
            assert not vr.ok
            assert any("contiguous 1..2" in error for error in vr.errors)

        def test_stream_missing_queries_rejected(self):
            data = self._bundle([1, 2], {1: self._full_tpch(), 2: self._full_tpch()[:21]})
            vr = ValidationResult("test")
            _validate_execution_consistency(data, vr)
            assert not vr.ok
            assert any("throughput stream 2 covers 21 of 22" in error for error in vr.errors)

        def test_query_referencing_unknown_stream_rejected(self):
            full = self._full_tpch()
            data = self._bundle([1, 2], {1: full, 2: full, 9: full})
            vr = ValidationResult("test")
            _validate_execution_consistency(data, vr)
            assert not vr.ok
            assert any("unknown stream_id 9" in error for error in vr.errors)

        def test_empty_stream_results_rejected(self):
            data = self._bundle([], {})
            vr = ValidationResult("test")
            _validate_execution_consistency(data, vr)
            assert not vr.ok
            assert any("non-empty stream_results" in error for error in vr.errors)

        def test_non_integer_stream_id_rejected(self):
            data = self._bundle([1, 2], {1: self._full_tpch(), 2: self._full_tpch()})
            data["phases"]["throughput_test"]["stream_results"][1] = {"success": True}
            vr = ValidationResult("test")
            _validate_execution_consistency(data, vr)
            assert not vr.ok
            assert any("must be an integer" in error for error in vr.errors)

        def test_non_clean_bundle_skips_stream_checks(self):
            full = self._full_tpch()
            data = self._bundle([1, 3], {1: full})
            data["summary"]["validation"] = "failed"
            vr = ValidationResult("test")
            _validate_execution_consistency(data, vr)
            assert vr.ok, vr.errors

        def test_non_completed_phase_skips_stream_checks(self):
            data = self._bundle([1, 3], {}, status="FAILED")
            vr = ValidationResult("test")
            _validate_execution_consistency(data, vr, allow_partial_validation=True)
            assert vr.ok, vr.errors

        def test_other_benchmark_skips_query_counts_but_checks_contiguity(self):
            data = self._bundle([1, 2], {1: ["Q1"], 2: ["Q1"]}, benchmark="ssb")
            vr = ValidationResult("test")
            _validate_execution_consistency(data, vr)
            assert vr.ok, vr.errors
            data = self._bundle([1, 3], {1: ["Q1"], 3: ["Q1"]}, benchmark="ssb")
            vr = ValidationResult("test")
            _validate_execution_consistency(data, vr)
            assert not vr.ok
            assert any("contiguous 1..2" in error for error in vr.errors)

        def test_tpcds_full_canonical_stream_passes(self):
            variant_ids = self._tpcds_variant_ids()
            data = self._bundle([1, 2], {1: variant_ids, 2: variant_ids}, benchmark="tpcds")
            vr = ValidationResult("test")
            _validate_execution_consistency(data, vr)
            assert vr.ok, vr.errors

        def test_power_stream_zero_queries_ignored(self):
            full = self._full_tpch()
            power = [
                {
                    "id": qid,
                    "status": "SUCCESS",
                    "run_type": "measurement",
                    "ms": 50,
                    "stream": 0,
                    **_passed_row_count(),
                }
                for qid in full
            ]
            data = self._bundle([1, 2], {1: full, 2: full})
            data["queries"].extend(power)
            vr = ValidationResult("test")
            _validate_execution_consistency(data, vr)
            assert vr.ok, vr.errors

        def test_query_without_usable_timing_not_counted(self):
            full = self._full_tpch()
            data = self._bundle([1, 2], {1: full, 2: full})
            data["queries"] = [q for q in data["queries"] if not (q["stream"] == 2 and q["id"] == "Q22")]
            data["queries"].append({"id": "Q22", "status": "SUCCESS", "run_type": "measurement", "stream": 2})
            vr = ValidationResult("test")
            _validate_execution_consistency(data, vr)
            assert not vr.ok
            assert any("throughput stream 2 covers 21 of 22" in error for error in vr.errors)

        def test_unsuccessful_stream_rejected(self):
            full = self._full_tpch()
            data = self._bundle([1, 2], {1: full, 2: full})
            data["phases"]["throughput_test"]["stream_results"][1]["success"] = False
            vr = ValidationResult("test")
            _validate_execution_consistency(data, vr)
            assert not vr.ok
            assert any("throughput stream 2 did not succeed" in error for error in vr.errors)

        def test_single_stream_rejected_for_tpch(self):
            data = self._bundle([1], {1: self._full_tpch()})
            vr = ValidationResult("test")
            _validate_execution_consistency(data, vr)
            assert not vr.ok
            assert any("at least 2 streams" in error for error in vr.errors)

        def test_stream_minimum_falls_back_without_schemas_package(self, monkeypatch):
            import importlib
            import sys

            monkeypatch.setitem(sys.modules, "benchbox.core.schemas", None)
            monkeypatch.delitem(sys.modules, "benchbox.validation.bundle")
            reloaded = importlib.import_module("benchbox.validation.bundle")
            assert reloaded.MIN_THROUGHPUT_STREAMS == 2

        def test_tpcds_short_stream_rejected(self):
            variant_ids = self._tpcds_variant_ids()
            data = self._bundle([1, 2], {1: variant_ids, 2: variant_ids[:-9]}, benchmark="TPCDS")
            vr = ValidationResult("test")
            _validate_execution_consistency(data, vr)
            assert not vr.ok
            assert any("of 99" in error and "canonical queries" in error for error in vr.errors)

        def _tpcds_variant_ids(self):
            ids: list[str] = []
            canonical = bundle_module.CANONICAL_LOGICAL_QUERY_IDS["tpcds"]
            for qid in sorted(canonical, key=int):
                if qid in ("14", "23", "24", "39"):
                    ids += [f"{qid}a", f"{qid}b"]
                else:
                    ids.append(qid)
            return ids

    def test_tpchavoc_requires_every_declared_variant(self):
        from benchbox.validation.bundle import TPCHAVOC_CANONICAL_VARIANTS

        data = _minimal_bundle()
        data["benchmark"]["id"] = "tpchavoc"
        data["queries"] = [
            {"id": query_id, "ms": 100, "status": "SUCCESS", "rows": 100}
            for query_id in sorted(TPCHAVOC_CANONICAL_VARIANTS)
        ]
        data["summary"]["queries"] = {"total": 220, "passed": 220, "failed": 0}
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert vr.ok, vr.errors

        data["queries"] = [query for query in data["queries"] if query["id"] != "12_v4"]
        data["summary"]["queries"] = {"total": 219, "passed": 219, "failed": 0}
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert not vr.ok
        assert any("covers 21 of 22 canonical queries" in error and "12_v4" in error for error in vr.errors)

        data["queries"].append({"id": "12_v4", "ms": 100, "status": "SUCCESS", "run_type": "warmup", "rows": 100})
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert not vr.ok
        assert any("12_v4" in error for error in vr.errors)

    @pytest.mark.parametrize("invalid", [{"ms": None}, {"test_type": "maintenance"}])
    def test_tpchavoc_requires_a_timed_scored_variant(self, invalid):
        from benchbox.validation.bundle import TPCHAVOC_CANONICAL_VARIANTS

        data = _minimal_bundle()
        data["benchmark"]["id"] = "tpchavoc"
        data["queries"] = [
            {"id": query_id, "ms": 100, "status": "SUCCESS", "rows": 100}
            for query_id in sorted(TPCHAVOC_CANONICAL_VARIANTS)
        ]
        data["queries"][0].update(invalid)
        data["summary"]["queries"] = {"total": 220, "passed": 220, "failed": 0}
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert not vr.ok
        assert any(data["queries"][0]["id"] in error for error in vr.errors)

    def test_tpchavoc_accepts_only_documented_engine_skips(self):
        from benchbox.validation.bundle import TPCHAVOC_CANONICAL_VARIANTS, TPCHAVOC_DOCUMENTED_SKIPS

        data = _minimal_bundle()
        data["benchmark"]["id"] = "tpchavoc"
        data["platform"]["name"] = "DataFusion"
        ids = TPCHAVOC_CANONICAL_VARIANTS - TPCHAVOC_DOCUMENTED_SKIPS["datafusion"]
        data["queries"] = [{"id": query_id, "ms": 100, "status": "SUCCESS", "rows": 100} for query_id in sorted(ids)]
        data["summary"]["queries"] = {"total": len(ids), "passed": len(ids), "failed": 0}
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert vr.ok, vr.errors

        data["queries"] = [query for query in data["queries"] if query["id"] != "2_v1"]
        data["queries"].append({"id": "FAKE", "ms": 100, "status": "SUCCESS"})
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert not vr.ok
        assert any("2_v1" in error for error in vr.errors)

    def test_tpchavoc_refuses_partial_duckdb_submission_missing_5v1(self):
        from benchbox.validation.bundle import TPCHAVOC_CANONICAL_VARIANTS

        variants = sorted(TPCHAVOC_CANONICAL_VARIANTS - {"5_v1"})
        data = _minimal_bundle()
        data["benchmark"]["id"] = "tpchavoc"
        data["platform"]["name"] = "DuckDB"
        data["run"]["query_subset"] = variants
        data["queries"] = [{"id": query_id, "ms": 100, "status": "SUCCESS", "rows": 100} for query_id in variants]
        data["summary"]["queries"] = {"total": len(variants), "passed": len(variants), "failed": 0}
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert not vr.ok
        assert any("5_v1" in error for error in vr.errors)

    def test_tpchavoc_mirror_skip_snapshot_matches_runtime_policy(self):
        from benchbox.core.tpchavoc.benchmark import TPCHavocBenchmark
        from benchbox.core.tpchavoc.variant_sets import VARIANT_REGISTRY
        from benchbox.sql_compat.rules.execution_filter.clickhouse_tpchavoc import (
            CLICKHOUSE_SERVER_TPCHAVOC_SKIPS,
            CLICKHOUSE_TPCHAVOC_SKIPS,
        )
        from benchbox.sql_compat.rules.execution_filter.cloud_tpchavoc import CLOUD_TPCHAVOC_SKIPS
        from benchbox.sql_compat.rules.execution_filter.datafusion_tpchavoc import DATAFUSION_TPCHAVOC_SKIPS
        from benchbox.sql_compat.rules.execution_filter.lakesail_tpchavoc import LAKESAIL_TPCHAVOC_SKIPS
        from benchbox.sql_compat.rules.execution_filter.postgres_tpchavoc import POSTGRES_TPCHAVOC_SKIPS
        from benchbox.sql_compat.rules.execution_filter.sqlite_tpchavoc import SQLITE_TPCHAVOC_SKIPS
        from benchbox.sql_compat.rules.execution_filter.starrocks_tpchavoc import STARROCKS_TPCHAVOC_SKIPS
        from benchbox.validation.bundle import (
            TPCHAVOC_CANONICAL_VARIANTS,
            TPCHAVOC_DOCUMENTED_SKIPS,
            _tpchavoc_documented_skips,
        )

        assert {
            f"{query}_v{variant}" for query, variants in VARIANT_REGISTRY.items() for variant in variants
        } == TPCHAVOC_CANONICAL_VARIANTS
        assert {
            "clickhouse-local": frozenset(CLICKHOUSE_TPCHAVOC_SKIPS),
            "clickhouse-server": frozenset(CLICKHOUSE_SERVER_TPCHAVOC_SKIPS),
            "datafusion": frozenset(DATAFUSION_TPCHAVOC_SKIPS),
            "lakesail": frozenset(LAKESAIL_TPCHAVOC_SKIPS),
            "postgres-extensions": frozenset(POSTGRES_TPCHAVOC_SKIPS),
            "snowflake": frozenset(CLOUD_TPCHAVOC_SKIPS["snowflake"]),
            "bigquery": frozenset(CLOUD_TPCHAVOC_SKIPS["bigquery"]),
            "sqlite": frozenset(SQLITE_TPCHAVOC_SKIPS),
            "starrocks": frozenset(STARROCKS_TPCHAVOC_SKIPS),
        } == TPCHAVOC_DOCUMENTED_SKIPS
        benchmark = object.__new__(TPCHavocBenchmark)
        for platform in (
            "DataFusion",
            "LakeSail",
            "clickhouse",
            "clickhouse-local",
            "clickhouse-server",
            "clickhouse-cloud",
            "ClickHouse (Local)",
            "ClickHouse Cloud",
            "PG-DuckDB",
            "PG-Mooncake",
            "Apache Doris",
            "Azure Synapse",
            "Fabric Warehouse",
            "SnowparkConnectAdapter",
            "TimescaleDB",
            "PostgreSQL",
            "postgres",
            "pg",
            "pgsql",
            "ClickHouse",
            "Redshift",
            "Synapse",
            "Fabric DW",
            "StarRocks",
            "Snowpark Connect",
            "DuckDB",
            "Snowflake",
            "Databricks",
            "BigQuery",
            "SQLite",
        ):
            assert _tpchavoc_documented_skips(platform) == frozenset(benchmark.get_platform_skip_queries(platform))

    @pytest.mark.parametrize(
        ("platform_name", "accepted"),
        [("postgres", False), ("postgresql", False), ("pg", False), ("pgsql", False), ("pg-duckdb", True)],
    )
    def test_tpchavoc_only_postgres_extensions_may_omit_window_variants(self, platform_name, accepted):
        from benchbox.validation.bundle import TPCHAVOC_CANONICAL_VARIANTS

        omitted = {"5_v9", "7_v9", "9_v9", "10_v9", "11_v9", "13_v9"}
        data = _minimal_bundle()
        data["benchmark"]["id"] = "tpchavoc"
        data["platform"]["name"] = platform_name
        ids = sorted(TPCHAVOC_CANONICAL_VARIANTS - omitted)
        data["queries"] = [{"id": query_id, "ms": 100, "status": "SUCCESS", "rows": 100} for query_id in ids]
        data["summary"]["queries"] = {"total": len(ids), "passed": len(ids), "failed": 0}
        vr = ValidationResult("test")

        _validate_bundle(data, vr)

        assert vr.ok is accepted, vr.errors

    def test_tpcds_paired_variants_cover_all_99_logical_queries(self):
        data = _minimal_bundle()
        data["benchmark"]["id"] = "tpcds"
        variants = {14, 23, 24, 39}
        ids = [f"Q{i}" for i in range(1, 100) if i not in variants]
        ids += [f"Q{i}{part}" for i in sorted(variants) for part in ("a", "b")]
        data["queries"] = [{"id": qid, "ms": 100, "status": "SUCCESS"} for qid in ids]
        data["summary"]["queries"] = {"total": 103, "passed": 103, "failed": 0}

        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert vr.ok, vr.errors

        data["queries"] = [query for query in data["queries"] if query["id"] != "Q14b"]
        data["summary"]["queries"] = {"total": 102, "passed": 102, "failed": 0}
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert not vr.ok

    def test_tpcds_bare_ids_cannot_replace_required_variant_pairs(self):
        variants = {14, 23, 24, 39}
        for missing_variant, expected_coverage, expected_missing in (
            (None, 95, "14, 23, 24, 39"),
            ("Q14b", 98, "14"),
        ):
            data = _minimal_bundle()
            data["benchmark"]["id"] = "tpcds"
            ids = [f"Q{i}" for i in range(1, 100)]
            if missing_variant is not None:
                ids += [f"Q{i}a" for i in sorted(variants)]
                ids += [f"Q{i}b" for i in sorted(variants) if f"Q{i}b" != missing_variant]
            data["queries"] = [{"id": qid, "ms": 100, "status": "SUCCESS"} for qid in ids]
            data["summary"]["queries"] = {"total": len(ids), "passed": len(ids), "failed": 0}

            vr = ValidationResult("test")
            _validate_bundle(data, vr)
            assert not vr.ok
            assert any(
                f"covers {expected_coverage} of 99 canonical queries" in error
                and f"missing: {expected_missing}" in error
                for error in vr.errors
            )

    def test_canonical_id_sets_agree_with_counts(self):
        from benchbox.validation.bundle import (
            CANONICAL_LOGICAL_QUERY_COUNTS,
            CANONICAL_LOGICAL_QUERY_IDS,
        )

        assert set(CANONICAL_LOGICAL_QUERY_IDS) == set(CANONICAL_LOGICAL_QUERY_COUNTS)
        for family, ids in CANONICAL_LOGICAL_QUERY_IDS.items():
            assert len(ids) == CANONICAL_LOGICAL_QUERY_COUNTS[family], family

    def test_ssb_and_clickbench_membership(self):
        from benchbox.validation.bundle import CANONICAL_LOGICAL_QUERY_IDS

        assert len(CANONICAL_LOGICAL_QUERY_IDS["ssb"]) == 13
        assert "1.1" in CANONICAL_LOGICAL_QUERY_IDS["ssb"]
        assert "4.3" in CANONICAL_LOGICAL_QUERY_IDS["ssb"]
        assert len(CANONICAL_LOGICAL_QUERY_IDS["clickbench"]) == 43
        data = _minimal_bundle()
        data["benchmark"]["id"] = "ssb"
        data["queries"] = [
            {"id": qid, "ms": 100, "status": "SUCCESS"}
            for qid in (
                "Q1.1",
                "Q1.2",
                "Q1.3",
                "Q2.1",
                "Q2.2",
                "Q2.3",
                "Q3.1",
                "Q3.2",
                "Q3.3",
                "Q3.4",
                "Q4.1",
                "Q4.2",
                "Q4.3",
            )
        ]
        data["summary"]["queries"] = {"total": 13, "passed": 13, "failed": 0}
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert vr.ok, vr.errors


class TestValidateManifestHash:
    @staticmethod
    def _hash_of(file_path: Path) -> str:
        import hashlib

        return hashlib.sha256(file_path.read_bytes()).hexdigest()

    def test_matching_hash_passes(self, tmp_path: Path):
        bundle_dir = tmp_path / "bundle"
        bundle_dir.mkdir()
        bundle_file = bundle_dir / "result.json"
        bundle_file.write_text(json.dumps(_minimal_bundle()), encoding="utf-8")

        manifest = bundle_dir / "submission-manifest.json"
        manifest.write_text(
            json.dumps({"bundle_file": "result.json", "bundle_hash": self._hash_of(bundle_file)}),
            encoding="utf-8",
        )

        vr = ValidationResult("test")
        _validate_manifest_hash(manifest, bundle_dir, vr)
        assert vr.ok

    def test_oversized_applied_companion_bytes_are_rejected(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(bundle_module, "APPLIED_COMPANION_MAX_BYTES", 32)
        bundle_file = tmp_path / "result.json"
        bundle_file.write_text(json.dumps(_minimal_bundle()), encoding="utf-8")
        companion = tmp_path / "result.applied.json"
        companion.write_text(json.dumps({"receipt": {"entries": [], "padding": "x" * 64}}), encoding="utf-8")
        manifest = tmp_path / "submission-manifest.json"
        manifest.write_text(
            json.dumps(
                {
                    "bundle_file": bundle_file.name,
                    "bundle_hash": self._hash_of(bundle_file),
                    "companion_hashes": {companion.name: self._hash_of(companion)},
                }
            ),
            encoding="utf-8",
        )

        vr = ValidationResult("test")
        _validate_manifest_hash(manifest, tmp_path, vr)

        assert any("byte limit" in error for error in vr.errors)

    def test_oversized_applied_receipt_entry_count_is_rejected(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(bundle_module, "APPLIED_RECEIPT_MAX_ENTRIES", 1)
        bundle_file = tmp_path / "result.json"
        bundle_file.write_text(json.dumps(_minimal_bundle()), encoding="utf-8")
        companion = tmp_path / "result.applied.json"
        companion.write_text(json.dumps({"receipt": {"entries": [{}, {}]}}), encoding="utf-8")
        manifest = tmp_path / "submission-manifest.json"
        manifest.write_text(
            json.dumps(
                {
                    "bundle_file": bundle_file.name,
                    "bundle_hash": self._hash_of(bundle_file),
                    "companion_hashes": {companion.name: self._hash_of(companion)},
                }
            ),
            encoding="utf-8",
        )

        vr = ValidationResult("test")
        _validate_manifest_hash(manifest, tmp_path, vr)

        assert any("entry limit" in error for error in vr.errors)

    def test_mismatched_hash_fails(self, tmp_path: Path):
        bundle_dir = tmp_path / "bundle"
        bundle_dir.mkdir()
        (bundle_dir / "result.json").write_text("{}", encoding="utf-8")

        manifest = bundle_dir / "submission-manifest.json"
        manifest.write_text(
            json.dumps({"bundle_file": "result.json", "bundle_hash": "deadbeef" * 8}),
            encoding="utf-8",
        )

        vr = ValidationResult("test")
        _validate_manifest_hash(manifest, bundle_dir, vr)
        assert not vr.ok
        assert any("hash mismatch" in e.lower() for e in vr.errors)
        assert any("result.json" in e for e in vr.errors)

    def test_missing_hash_field_errors(self, tmp_path: Path):
        manifest = tmp_path / "submission-manifest.json"
        manifest.write_text(json.dumps({"bundle_file": "result.json"}), encoding="utf-8")

        vr = ValidationResult("test")
        _validate_manifest_hash(manifest, tmp_path, vr)
        assert not vr.ok
        assert any("no bundle_hash" in e for e in vr.errors)

    def test_missing_bundle_file_field_errors(self, tmp_path: Path):
        manifest = tmp_path / "submission-manifest.json"
        manifest.write_text(json.dumps({"bundle_hash": "deadbeef" * 8}), encoding="utf-8")

        vr = ValidationResult("test")
        _validate_manifest_hash(manifest, tmp_path, vr)
        assert not vr.ok
        assert any("no bundle_file" in e for e in vr.errors)

    @pytest.mark.parametrize("bad_hash", [123, None, ["abc"], {"hash": "x"}])
    def test_non_string_hash_errors(self, tmp_path: Path, bad_hash):
        manifest = tmp_path / "submission-manifest.json"
        manifest.write_text(
            json.dumps({"bundle_file": "result.json", "bundle_hash": bad_hash}),
            encoding="utf-8",
        )

        vr = ValidationResult("test")
        _validate_manifest_hash(manifest, tmp_path, vr)
        assert not vr.ok
        assert any("no bundle_hash" in e for e in vr.errors)

    def test_companion_hash_mismatch_fails(self, tmp_path: Path):
        bundle_dir = tmp_path / "bundle"
        bundle_dir.mkdir()
        bundle_file = bundle_dir / "result.json"
        bundle_file.write_text(json.dumps(_minimal_bundle()), encoding="utf-8")
        plans_file = bundle_dir / "result.plans.json"
        plans_file.write_text("{}", encoding="utf-8")

        manifest = bundle_dir / "submission-manifest.json"
        manifest.write_text(
            json.dumps(
                {
                    "bundle_file": "result.json",
                    "bundle_hash": self._hash_of(bundle_file),
                    "companion_hashes": {"result.plans.json": "wrong" + "0" * 59},
                }
            ),
            encoding="utf-8",
        )

        vr = ValidationResult("test")
        _validate_manifest_hash(manifest, bundle_dir, vr)
        assert not vr.ok
        assert any("Companion hash mismatch" in e and "result.plans.json" in e for e in vr.errors)

    @pytest.mark.parametrize(
        "unsafe_name",
        [
            "../escape.json",
            "subdir/result.json",
            "/etc/passwd",
            "..",
            "a\x00b.json",
            "a\\b.json",
        ],
    )
    def test_unsafe_bundle_filename_rejected(self, tmp_path: Path, unsafe_name: str):
        bundle_dir = tmp_path / "bundle"
        bundle_dir.mkdir()
        manifest = bundle_dir / "submission-manifest.json"
        manifest.write_text(
            json.dumps({"bundle_file": unsafe_name, "bundle_hash": "a" * 64}),
            encoding="utf-8",
        )

        vr = ValidationResult("test")
        _validate_manifest_hash(manifest, bundle_dir, vr)
        assert not vr.ok
        assert any("Unsafe bundle_file" in e for e in vr.errors)

    def test_unsafe_companion_filename_rejected(self, tmp_path: Path):
        bundle_dir = tmp_path / "bundle"
        bundle_dir.mkdir()
        bundle_file = bundle_dir / "result.json"
        bundle_file.write_text(json.dumps(_minimal_bundle()), encoding="utf-8")

        manifest = bundle_dir / "submission-manifest.json"
        manifest.write_text(
            json.dumps(
                {
                    "bundle_file": "result.json",
                    "bundle_hash": self._hash_of(bundle_file),
                    "companion_hashes": {"../escape.plans.json": "a" * 64},
                }
            ),
            encoding="utf-8",
        )

        vr = ValidationResult("test")
        _validate_manifest_hash(manifest, bundle_dir, vr)
        assert not vr.ok
        assert any("Unsafe companion filename" in e for e in vr.errors)

    def test_robust_when_corpus_already_populated(self, tmp_path: Path):
        bundle_dir = tmp_path / "bundle"
        bundle_dir.mkdir()
        bundle_file = bundle_dir / "result.json"
        bundle_file.write_text(json.dumps(_minimal_bundle()), encoding="utf-8")

        manifest = bundle_dir / "submission-manifest.json"
        manifest.write_text(
            json.dumps({"bundle_file": "result.json", "bundle_hash": self._hash_of(bundle_file)}),
            encoding="utf-8",
        )

        (bundle_dir / "other_existing_1.json").write_text("{}", encoding="utf-8")
        (bundle_dir / "other_existing_2.json").write_text("{}", encoding="utf-8")

        vr = ValidationResult("test")
        _validate_manifest_hash(manifest, bundle_dir, vr)
        assert vr.ok, f"Expected pass with sibling bundles present, got: {vr.errors}"


class TestDiscoverBundles:
    def test_finds_primary_bundles(self, tmp_path: Path):
        (tmp_path / "result.json").write_text("{}", encoding="utf-8")
        (tmp_path / "result.plans.json").write_text("{}", encoding="utf-8")
        (tmp_path / "result.tuning.json").write_text("{}", encoding="utf-8")
        (tmp_path / "result.applied.json").write_text("{}", encoding="utf-8")
        (tmp_path / "result.manifest.json").write_text("{}", encoding="utf-8")
        (tmp_path / "corpus-inventory.json").write_text("{}", encoding="utf-8")
        (tmp_path / "submission-manifest.json").write_text("{}", encoding="utf-8")

        found = discover_bundles(tmp_path)
        assert len(found) == 1
        assert found[0].name == "result.json"

    def test_ignores_json_named_directories_and_companions_case_insensitively(self, tmp_path: Path):
        (tmp_path / "directory.json").mkdir()
        (tmp_path / "result.JSON").write_text("{}", encoding="utf-8")
        (tmp_path / "result.APPLIED.JSON").write_text("{}", encoding="utf-8")

        assert discover_bundles(tmp_path) == [tmp_path / "result.JSON"]


class TestValidateBundles:
    def test_valid_file(self, valid_bundle_file: Path):
        results = validate_bundles([valid_bundle_file])
        assert len(results) == 1
        assert results[0].ok

    def test_invalid_json(self, tmp_path: Path):
        bad = tmp_path / "bad.json"
        bad.write_text("not json", encoding="utf-8")
        results = validate_bundles([bad])
        assert len(results) == 1
        assert not results[0].ok
        assert any("Invalid JSON" in e for e in results[0].errors)

    def test_conflicting_schema_aliases_are_reported_per_bundle(self, tmp_path: Path):
        bundle = tmp_path / "conflicting.json"
        payload = _minimal_bundle()
        payload["result_schema_version"] = "2.2"
        payload["version"] = "2.1"
        bundle.write_text(json.dumps(payload), encoding="utf-8")

        results = validate_bundles([bundle])

        assert len(results) == 1
        assert not results[0].ok
        assert any("must match" in error for error in results[0].errors)

    def test_nonexistent_file(self, tmp_path: Path):
        missing = tmp_path / "nope.json"
        results = validate_bundles([missing])
        assert len(results) == 1
        assert not results[0].ok

    def test_json_named_directory_returns_clean_validation_error(self, tmp_path: Path):
        directory = tmp_path / "not-a-bundle.json"
        directory.mkdir()

        results = validate_bundles([directory])

        assert not results[0].ok
        assert any("regular file" in error for error in results[0].errors)

    def test_unlisted_adjacent_applied_companion_still_obeys_caps(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(bundle_module, "APPLIED_COMPANION_MAX_BYTES", 32)
        bundle = tmp_path / "result.json"
        bundle.write_text(json.dumps(_minimal_bundle()), encoding="utf-8")
        (tmp_path / "result.applied.json").write_text(
            json.dumps({"receipt": {"entries": [], "padding": "x" * 64}}), encoding="utf-8"
        )

        results = validate_bundles([bundle])

        assert not results[0].ok
        assert any("byte limit" in error for error in results[0].errors)

    def test_non_object_json(self, tmp_path: Path):
        f = tmp_path / "array.json"
        f.write_text("[]", encoding="utf-8")
        results = validate_bundles([f])
        assert not results[0].ok
        assert any("JSON object" in e for e in results[0].errors)

    def test_explicit_manifest_paths_are_ignored(self, tmp_path: Path):
        bundle = tmp_path / "result.json"
        bundle.write_text(json.dumps(_minimal_bundle()), encoding="utf-8")
        manifest = tmp_path / "result.manifest.json"
        manifest.write_text(
            json.dumps(
                {
                    "bundle_file": bundle.name,
                    "bundle_hash": hashlib.sha256(bundle.read_bytes()).hexdigest(),
                }
            ),
            encoding="utf-8",
        )

        results = validate_bundles([bundle, manifest])

        assert len(results) == 1
        assert results[0].ok

    def test_present_but_empty_manifest_fails_end_to_end(self, tmp_path: Path):
        bundle = tmp_path / "result.json"
        bundle.write_text(json.dumps(_minimal_bundle()), encoding="utf-8")
        manifest = tmp_path / "result.manifest.json"
        manifest.write_text(json.dumps({}), encoding="utf-8")

        results = validate_bundles([bundle])

        assert len(results) == 1
        assert not results[0].ok
        assert any("bundle_hash" in e or "bundle_file" in e for e in results[0].errors)

    def test_missing_sidecar_passes_by_default(self, valid_bundle_file: Path):
        results = validate_bundles([valid_bundle_file])
        assert results[0].ok

    def test_require_manifest_errors_on_missing_sidecar(self, valid_bundle_file: Path):
        results = validate_bundles([valid_bundle_file], require_manifest=True)
        assert len(results) == 1
        assert not results[0].ok
        assert any("manifest not found" in e.lower() for e in results[0].errors)

    def test_require_manifest_passes_when_sidecar_present(self, tmp_path: Path):
        bundle = tmp_path / "result.json"
        bundle.write_text(json.dumps(_minimal_bundle()), encoding="utf-8")
        manifest = tmp_path / "result.manifest.json"
        manifest.write_text(
            json.dumps(
                {
                    "bundle_file": bundle.name,
                    "bundle_hash": hashlib.sha256(bundle.read_bytes()).hexdigest(),
                }
            ),
            encoding="utf-8",
        )
        results = validate_bundles([bundle], require_manifest=True)
        assert results[0].ok


class TestInternalSourceComplianceExemption:
    REFUSED = ("unofficial_nonstandard", "unofficial_subscale")

    def _bundle(
        self,
        tmp_path: Path,
        compliance: str | None,
        source: str | None,
        *,
        manifest_name: str = "result.manifest.json",
        bundle_file: str | None = None,
    ):
        data = _minimal_bundle()
        if compliance is not None:
            data["benchmark"]["compliance_class"] = compliance
        if compliance in self.REFUSED:
            data["benchmark"]["scale_factor"] = 0.01
        bundle = tmp_path / "result.json"
        bundle.write_text(json.dumps(data), encoding="utf-8")
        manifest = {
            "bundle_file": bundle_file or bundle.name,
            "bundle_hash": hashlib.sha256(bundle.read_bytes()).hexdigest(),
        }
        if source is not None:
            manifest["result_source"] = source
        (tmp_path / manifest_name).write_text(json.dumps(manifest), encoding="utf-8")
        return bundle

    @pytest.mark.parametrize("compliance", REFUSED)
    def test_internal_source_bundle_with_refused_class_passes(self, tmp_path, compliance):
        bundle = self._bundle(tmp_path, compliance, "internal")
        (vr,) = validate_bundles([bundle], require_manifest=True, trust_internal_source=True)
        assert vr.ok, vr.errors

    @pytest.mark.parametrize("compliance", REFUSED)
    @pytest.mark.parametrize("source", ["community", "vendor", None])
    def test_non_internal_source_bundle_with_refused_class_is_rejected(self, tmp_path, compliance, source):
        bundle = self._bundle(tmp_path, compliance, source)
        (vr,) = validate_bundles([bundle], require_manifest=True, trust_internal_source=True)
        assert not vr.ok
        assert any("not accepted for public submissions" in e or "compliance_class" in e for e in vr.errors)

    @pytest.mark.parametrize("compliance", REFUSED)
    def test_bundle_without_manifest_is_rejected(self, tmp_path, compliance):
        data = _minimal_bundle()
        data["benchmark"]["compliance_class"] = compliance
        data["benchmark"]["scale_factor"] = 0.01
        bundle = tmp_path / "result.json"
        bundle.write_text(json.dumps(data), encoding="utf-8")
        (vr,) = validate_bundles([bundle], trust_internal_source=True)
        assert not vr.ok
        assert any("not accepted for public submissions" in e or "compliance_class" in e for e in vr.errors)

    def test_internal_manifest_naming_another_bundle_does_not_exempt(self, tmp_path):
        bundle = self._bundle(tmp_path, "unofficial_subscale", "internal", bundle_file="other.json")
        (vr,) = validate_bundles([bundle], trust_internal_source=True)
        assert not vr.ok
        assert any("not accepted for public submissions" in e or "compliance_class" in e for e in vr.errors)

    def test_internal_source_exemption_does_not_apply_to_invalid_class_values(self, tmp_path):
        bundle = self._bundle(tmp_path, "Official", "internal")
        (vr,) = validate_bundles([bundle], require_manifest=True, trust_internal_source=True)
        assert not vr.ok
        assert any("not accepted for public submissions" in e or "compliance_class" in e for e in vr.errors)

    def test_internal_source_exempts_gateway_routed_bundle(self, tmp_path):
        data = _minimal_bundle()
        data["benchmark"]["compliance_class"] = "official"
        data["platform"]["gateway"] = {"name": "espresso", "routed": True}
        data["normalized_cost"] = _normalized_cost_block(cost=None, status="not_comparable_gateway")
        bundle = tmp_path / "result.json"
        bundle.write_text(json.dumps(data), encoding="utf-8")
        (tmp_path / "result.manifest.json").write_text(
            json.dumps(
                {
                    "bundle_file": bundle.name,
                    "bundle_hash": hashlib.sha256(bundle.read_bytes()).hexdigest(),
                    "result_source": "internal",
                }
            ),
            encoding="utf-8",
        )
        (vr,) = validate_bundles([bundle], require_manifest=True, trust_internal_source=True)
        assert vr.ok, vr.errors

    @pytest.mark.parametrize("compliance", REFUSED)
    def test_internal_source_is_not_trusted_by_default(self, tmp_path, compliance):
        bundle = self._bundle(tmp_path, compliance, "internal")
        (vr,) = validate_bundles([bundle], require_manifest=True)
        assert not vr.ok
        assert any("not accepted for public submissions" in e or "compliance_class" in e for e in vr.errors)

    @pytest.mark.parametrize("compliance", REFUSED)
    def test_cli_exempts_internal_bundle_only_with_trust_flag(self, tmp_path, compliance):
        bundle = self._bundle(tmp_path, compliance, "internal")
        assert main([str(bundle), "--require-manifest"]) == 1
        assert main([str(bundle), "--require-manifest", "--trust-internal-source"]) == 0

    def test_cli_trust_flag_does_not_exempt_community_bundle(self, tmp_path):
        bundle = self._bundle(tmp_path, "unofficial_subscale", "community")
        assert main([str(bundle), "--require-manifest", "--trust-internal-source"]) == 1


class TestRequireManifestCli:
    def test_cli_require_manifest_flag_fails_missing_sidecar(self, tmp_path: Path, capsys):
        bundle = tmp_path / "result.json"
        bundle.write_text(json.dumps(_minimal_bundle()), encoding="utf-8")
        rc = main([str(bundle), "--require-manifest"])
        assert rc == 1

    def test_cli_without_flag_allows_missing_sidecar(self, tmp_path: Path, capsys):
        bundle = tmp_path / "result.json"
        bundle.write_text(json.dumps(_minimal_bundle()), encoding="utf-8")
        rc = main([str(bundle)])
        assert rc == 0


class TestAllowPartialValidation:
    def test_cli_community_default_rejects_partial(self, tmp_path: Path, capsys):
        bundle = tmp_path / "partial.json"
        data = _minimal_bundle()
        data["summary"]["validation"] = "partial"
        bundle.write_text(json.dumps(data), encoding="utf-8")
        assert main([str(bundle)]) == 1
        captured = capsys.readouterr()
        assert "must be 'passed'" in captured.out or "must be 'passed'" in captured.err

    def test_cli_allow_partial_accepts_seed_shaped_partial(self, tmp_path: Path, capsys):
        bundle = tmp_path / "partial.json"
        data = _minimal_bundle()
        data["summary"]["validation"] = "partial"
        bundle.write_text(json.dumps(data), encoding="utf-8")
        assert main([str(bundle), "--allow-partial-validation"]) == 0

    def test_allow_partial_still_rejects_private_path_leaks(self, tmp_path: Path, capsys):
        bundle = tmp_path / "leaky-partial.json"
        data = _minimal_bundle()
        data["summary"]["validation"] = "partial"
        data["platform"]["config"] = {"working_dir": "/Users/alice/private"}
        bundle.write_text(json.dumps(data), encoding="utf-8")
        assert main([str(bundle), "--allow-partial-validation"]) == 1


class TestFormatters:
    def test_format_summary_includes_counts(self, valid_bundle_file: Path):
        results = validate_bundles([valid_bundle_file])
        summary = format_summary(results)
        assert "1 bundle" in summary
        assert "0 error" in summary

    def test_format_pr_comment_markdown(self, valid_bundle_file: Path):
        results = validate_bundles([valid_bundle_file])
        md = format_pr_comment(results)
        assert "## Submission Validation: PASSED" in md
        assert "tpch" in md
        assert "DuckDB" in md


class TestMain:
    def test_no_args_returns_1(self):
        assert main([]) == 1

    def test_valid_dir(self, bundle_dir: Path):
        assert main([str(bundle_dir)]) == 0

    def test_invalid_bundle(self, tmp_path: Path):
        bad = tmp_path / "bad.json"
        bad.write_text(json.dumps({"version": "1.0"}), encoding="utf-8")
        assert main([str(bad)]) == 1

    def test_malformed_public_companion_fails_closed(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        bundle = tmp_path / "tpch_result.json"
        bundle.write_text(json.dumps(_minimal_bundle()), encoding="utf-8")
        bundle.with_name("tpch_result.plans.json").write_text(
            '{"plan": "/Users/alice/private" not-json',
            encoding="utf-8",
        )

        assert main([str(bundle)]) == 1
        assert "Malformed public companion JSON" in capsys.readouterr().out

    def test_case_insensitive_companion_name_is_privacy_scanned(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ):
        bundle = tmp_path / "tpch_result.json"
        bundle.write_text(json.dumps(_minimal_bundle()), encoding="utf-8")
        bundle.with_name("tpch_result.PLANS.JSON").write_text(
            json.dumps({"path": "/Users/alice/private"}),
            encoding="utf-8",
        )

        assert main([str(bundle)]) == 1
        output = capsys.readouterr().out
        assert "PLANS.JSON" in output
        assert "private absolute paths" in output


class TestOverrideContract:
    def test_require_override_dual_records_and_keeps_ok(self):
        from benchbox.validation.bundle import RULES, RULES_VERSION

        vr = ValidationResult("test")
        vr.require_override("timing-plateau", "span 4400-4500ms")
        vr.require_override("timing-plateau", "span 4400-4500ms")
        assert vr.ok
        assert vr.override_required == ["timing-plateau"]
        assert vr.warnings.count("span 4400-4500ms") == 2
        assert RULES_VERSION == "1"
        assert {r[0]: r[2] for r in RULES} == {
            "timing-plateau": "warn-require-override",
            "scale-invariant": "warn-require-override",
            "floor-outlier": "info",
            "small-scale-floor": "warn-require-override",
        }

    def test_require_override_rejects_unknown_rule_id(self):
        vr = ValidationResult("test")
        with pytest.raises(ValueError, match="unknown rubric rule"):
            vr.require_override("not-a-rule", "phantom")

    def test_plateau_and_floor_promoted_to_overrides(self):
        vr = ValidationResult("test")
        _validate_bundle(
            _timing_bundle(_flat_queries(base=4400.0), scale_factor=0.1), vr, allow_partial_validation=True
        )
        assert vr.ok, vr.errors
        assert sorted(vr.override_required) == ["small-scale-floor", "timing-plateau"]

    def test_floor_outlier_stays_informational(self, tmp_path):
        slow, _, _ = TestFloorOutlier()._peer_set(tmp_path, [4500.0, 350.0, 300.0])
        assert slow.ok
        assert "floor-outlier" not in slow.override_required
        assert any("floor-outlier" in w for w in slow.warnings)

    def test_unsatisfied_mapping(self):
        from benchbox.validation.bundle import unsatisfied_override_rules

        vr = ValidationResult("b.json")
        vr.require_override("timing-plateau", "flat")
        assert unsatisfied_override_rules([vr]) == {"b.json": ["timing-plateau"]}
        assert unsatisfied_override_rules([ValidationResult("clean.json")]) == {}

    def test_validation_failed_contract(self):
        from benchbox.validation.bundle import validation_failed

        assert not validation_failed([ValidationResult("clean.json")])
        finding = ValidationResult("flat.json")
        finding.require_override("timing-plateau", "flat")
        assert validation_failed([finding])
        assert not validation_failed([finding], strict_overrides=False)
        errored = ValidationResult("bad.json")
        errored.error("boom")
        assert validation_failed([errored])
        assert validation_failed([errored], strict_overrides=False)

    def test_pr_comment_strict_fails_header_with_overrides(self):
        from benchbox.validation.bundle import format_pr_comment

        vr = ValidationResult("flat.json")
        vr.require_override("timing-plateau", "flat")
        strict = format_pr_comment([vr])
        assert "## Submission Validation: FAILED" in strict
        assert "### Overrides required (rules v1)" in strict
        assert "`timing-plateau`" in strict
        mirror = format_pr_comment([vr], strict_overrides=False)
        assert "## Submission Validation: PASSED" in mirror
        assert "advisory only" in mirror

    def test_exit_contract_community_vs_mirror(self, tmp_path, capsys):
        bundle = _write_plateau_bundle(tmp_path)
        assert main([str(bundle)]) == 1
        captured = capsys.readouterr()
        assert "requires overrides: timing-plateau" in captured.out + captured.err
        assert main([str(bundle), "--allow-partial-validation"]) == 0

    def test_rules_version_flag(self, capsys):
        assert main(["--rules-version"]) == 0
        out = capsys.readouterr().out
        assert "rules version: 1" in out
        assert "timing-plateau" in out

    def test_unknown_flag_fails_closed(self, tmp_path, capsys):
        bundle = tmp_path / "b.json"
        bundle.write_text(json.dumps(_minimal_bundle()), encoding="utf-8")
        assert main([str(bundle), "--bogus-flag"]) == 2
        assert "unrecognized flag" in capsys.readouterr().err


def _override_doc(*rules, **kw):
    doc = {
        "rules": [{"rule": rule, "rule_version": "1"} for rule in rules or ("timing-plateau",)],
        "reason": "verified against profiler trace",
        "evidence": "https://example.com/trace",
        "expires": "single-batch",
        "approver": "reviewer2",
    }
    doc.update(kw)
    return doc


def _write_plateau_bundle(tmp_path, name="flat.json", scale_factor=1.0):
    bundle = tmp_path / name
    bundle.write_text(
        json.dumps(_timing_bundle(_flat_queries(base=4400.0), scale_factor=scale_factor)), encoding="utf-8"
    )
    return bundle


class TestOverrideDocument:
    def test_valid_document_accepts(self):
        from benchbox.validation.bundle import validate_override_document

        assert validate_override_document(_override_doc(), bundle_stem="flat") == []

    def test_expiry_matrix(self):
        from benchbox.validation.bundle import validate_override_document

        assert validate_override_document(_override_doc(expires="2999-01-01"), bundle_stem="flat") == []
        expired = validate_override_document(_override_doc(expires="2000-01-01"), bundle_stem="flat")
        assert any("expired" in e for e in expired)
        bad = validate_override_document(_override_doc(expires="next Friday"), bundle_stem="flat")
        assert any("YYYY-MM-DD" in e for e in bad)
        nonstr = validate_override_document(_override_doc(expires=20260101), bundle_stem="flat")
        assert any("YYYY-MM-DD" in e for e in nonstr)

    def test_unknown_rule_and_wrong_severity_refused(self):
        from benchbox.validation.bundle import validate_override_document

        unknown = validate_override_document(_override_doc("nope"), bundle_stem="flat")
        assert any("not a known rubric rule" in e for e in unknown)
        info = validate_override_document(_override_doc("floor-outlier"), bundle_stem="flat")
        assert any("only warn-require-override rules are overridable" in e for e in info)

    def test_version_pin_required_and_exact(self):
        from benchbox.validation.bundle import validate_override_document

        doc = _override_doc()
        del doc["rules"][0]["rule_version"]
        assert any("exactly rule and rule_version" in e for e in validate_override_document(doc, bundle_stem="flat"))
        stale_doc = _override_doc()
        stale_doc["rules"][0]["rule_version"] = "0"
        stale = validate_override_document(stale_doc, bundle_stem="flat")
        assert any("does not match registry version" in e for e in stale)

    def test_shape_and_content_guards(self):
        from benchbox.validation.bundle import validate_override_document

        assert validate_override_document(["x"], bundle_stem="flat") != []
        assert any(
            "unknown fields" in e for e in validate_override_document(_override_doc(aprover="x"), bundle_stem="flat")
        )
        assert any(
            "missing fields" in e for e in validate_override_document({"rule": "timing-plateau"}, bundle_stem="flat")
        )
        assert any(
            "non-empty string" in e for e in validate_override_document(_override_doc(reason="  "), bundle_stem="flat")
        )
        assert any(
            "non-empty list" in e for e in validate_override_document(_override_doc(bundles=[]), bundle_stem="flat")
        )
        assert any(
            "own stem" in e for e in validate_override_document(_override_doc(bundles=["other"]), bundle_stem="flat")
        )
        assert validate_override_document(_override_doc(bundles=["flat", "flat2"]), bundle_stem="flat") == []


class TestOverrideSatisfaction:
    def test_valid_artifact_satisfies_finding(self, tmp_path):
        from benchbox.validation.bundle import unsatisfied_override_rules

        bundle = _write_plateau_bundle(tmp_path, scale_factor=0.1)
        bundle.with_name("flat.override.json").write_text(
            json.dumps(_override_doc("timing-plateau", "small-scale-floor")), encoding="utf-8"
        )
        (vr,) = validate_bundles([bundle], allow_partial_validation=True)
        assert vr.ok, vr.errors
        assert vr.override_required == ["timing-plateau", "small-scale-floor"]
        assert unsatisfied_override_rules([vr]) == {}

    def test_satisfaction_narrows_unsatisfied_map(self, tmp_path):
        from benchbox.validation.bundle import unsatisfied_override_rules

        bundle = _write_plateau_bundle(tmp_path, scale_factor=0.1)
        bundle.with_name("flat.override.json").write_text(json.dumps(_override_doc("timing-plateau")), encoding="utf-8")
        (vr,) = validate_bundles([bundle], allow_partial_validation=True)
        assert vr.ok, vr.errors
        assert unsatisfied_override_rules([vr]) == {str(bundle): ["small-scale-floor"]}

    def test_malformed_artifact_errors_in_both_lanes(self, tmp_path):
        bundle = _write_plateau_bundle(tmp_path)
        bundle.with_name("flat.override.json").write_text("{not json", encoding="utf-8")
        (vr,) = validate_bundles([bundle])
        assert not vr.ok
        assert any("override artifact" in e for e in vr.errors)
        (mirror,) = validate_bundles([bundle], allow_partial_validation=True)
        assert not mirror.ok

    def test_expired_artifact_satisfies_nothing(self, tmp_path):
        bundle = _write_plateau_bundle(tmp_path)
        artifact = bundle.with_name("flat.override.json")
        artifact.write_text(json.dumps(_override_doc()), encoding="utf-8")
        assert main([str(bundle)]) == 0
        artifact.write_text(json.dumps(_override_doc(expires="2000-01-01")), encoding="utf-8")
        (vr,) = validate_bundles([bundle])
        assert vr.errors == ["override artifact flat.override.json: override artifact expired on 2000-01-01"]
        assert main([str(bundle)]) == 1

    def test_main_passes_with_valid_artifact(self, tmp_path, capsys):
        bundle = _write_plateau_bundle(tmp_path)
        bundle.with_name("flat.override.json").write_text(
            json.dumps(_override_doc("timing-plateau", "small-scale-floor")), encoding="utf-8"
        )
        assert main([str(bundle), "--allow-partial-validation"]) == 0
        out = capsys.readouterr().out
        assert "override(s) required" in out

    def test_override_companion_excluded_from_discovery(self, tmp_path):
        from benchbox.validation.bundle import is_primary_bundle_file

        bundle = _write_plateau_bundle(tmp_path)
        artifact = bundle.with_name("flat.override.json")
        artifact.write_text(json.dumps(_override_doc()), encoding="utf-8")
        assert not is_primary_bundle_file(artifact)

    def test_override_companion_privacy_scanned(self, tmp_path, capsys):
        bundle = _write_plateau_bundle(tmp_path)
        artifact = bundle.with_name("flat.override.json")
        artifact.write_text(json.dumps(_override_doc()), encoding="utf-8")
        assert main([str(bundle)]) == 0
        artifact.write_text(json.dumps(_override_doc(reason="see /Users/alice/private notes")), encoding="utf-8")
        capsys.readouterr()
        assert main([str(bundle)]) == 1
        captured = capsys.readouterr()
        assert (
            "Public privacy contract rejects private absolute paths in flat.override.json at field(s): reason"
            in captured.out + captured.err
        )


class TestTPCHavocVariantRowCountConsistency:
    @staticmethod
    def _tpchavoc_bundle(*, q16_v6_rows: int = 296) -> dict:
        queries = []
        for q_num in range(1, 23):
            for v_num in range(1, 11):
                qid = f"{q_num}_v{v_num}"
                rows = q16_v6_rows if qid == "16_v6" else (296 if q_num == 16 else 10)
                queries.append(
                    {
                        "id": qid,
                        "ms": 15.0 + v_num,
                        "rows": rows,
                        "status": "SUCCESS",
                        "run_type": "measurement",
                    }
                )
        data = _minimal_bundle()
        data["benchmark"] = {"id": "tpchavoc", "name": "TPC-Havoc", "scale_factor": 0.01}
        data["summary"]["queries"] = {"total": 220, "passed": 220, "failed": 0}
        data["queries"] = queries
        return data

    def test_known_defect_id_accepted_in_manifest(self):
        vr = ValidationResult("test")
        _validate_manifest_provenance(
            {"known_defects": ["defective-tpchavoc-variant-divergence"]},
            Path("/repo/results-data/bundles/tpchavoc_result.json"),
            vr,
        )
        assert vr.ok, vr.errors

    def test_consistent_variant_row_counts_pass(self):
        vr = ValidationResult("test")
        _validate_bundle(self._tpchavoc_bundle(q16_v6_rows=296), vr)
        assert vr.ok, vr.errors

    def test_divergent_variant_row_counts_rejected_for_submission(self, tmp_path: Path):
        bundle_path = tmp_path / "tpchavoc_sf001_duckdb.json"
        bundle_path.write_text(json.dumps(self._tpchavoc_bundle(q16_v6_rows=0)), encoding="utf-8")

        (vr,) = validate_bundles([bundle_path])
        assert not vr.ok
        assert any("tpchavoc query 16 variants report inconsistent row counts" in err for err in vr.errors)
        assert any("16_v6=0" in err for err in vr.errors)

    def test_tagged_sidecar_warns_in_mirror_lane_but_still_fails_submission_lane(self, tmp_path: Path):
        bundle_path = tmp_path / "tpchavoc_sf001_duckdb.json"
        bundle_bytes = json.dumps(self._tpchavoc_bundle(q16_v6_rows=0)).encode("utf-8")
        bundle_path.write_bytes(bundle_bytes)

        (untagged_mirror,) = validate_bundles([bundle_path], allow_partial_validation=True)
        assert not untagged_mirror.ok
        assert any("tpchavoc query 16 variants report inconsistent row counts" in err for err in untagged_mirror.errors)

        manifest = {
            "bundle_file": bundle_path.name,
            "bundle_hash": hashlib.sha256(bundle_bytes).hexdigest(),
            "known_defects": ["defective-tpchavoc-variant-divergence"],
        }
        bundle_path.with_name(f"{bundle_path.stem}.manifest.json").write_text(
            json.dumps(manifest),
            encoding="utf-8",
        )

        (submission_vr,) = validate_bundles([bundle_path], allow_partial_validation=False)
        assert not submission_vr.ok
        assert any("tpchavoc query 16 variants report inconsistent row counts" in err for err in submission_vr.errors)

        (tagged_mirror,) = validate_bundles([bundle_path], allow_partial_validation=True)
        assert tagged_mirror.ok, tagged_mirror.errors
        assert any(
            "tpchavoc query 16 variants report inconsistent row counts" in warn for warn in tagged_mirror.warnings
        )

    def test_divergent_row_counts_rejected_when_summary_validation_not_passed(self):
        data = self._tpchavoc_bundle(q16_v6_rows=0)
        data["summary"]["validation"] = "partial"
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert not vr.ok
        assert any("tpchavoc query 16 variants report inconsistent row counts" in err for err in vr.errors)

    def test_missing_or_invalid_rows_rejected_for_successful_variant(self):
        data = _with_measurement_row_count_evidence(self._tpchavoc_bundle(q16_v6_rows=296))
        for q in data["queries"]:
            if q.get("id") == "16_v6":
                del q["rows"]
                break
        vr = ValidationResult("test")
        _validate_bundle(data, vr)
        assert not vr.ok
        assert any(
            "tpchavoc query 16_v6 has successful status 'SUCCESS' but missing or invalid rows" in err
            for err in vr.errors
        )


@pytest.mark.parametrize(
    ("environment", "ok"),
    [
        ({"execution_class": "container", "container_runtime": "docker"}, True),
        ({"client_host": {"execution_class": "native"}}, True),
        ({"execution_class": "vm"}, False),
        ({"execution_class": "native", "container_runtime": "docker"}, False),
        ({"execution_class": "container", "client_host": {"execution_class": "native"}}, False),
    ],
)
def test_bundle_environment_execution_class_is_validated(environment, ok):
    data = _minimal_bundle()
    data["environment"] = environment
    vr = ValidationResult("test")
    bundle_module._validate_environment_execution_class(data, vr)
    assert vr.ok is ok


@pytest.mark.parametrize(
    ("environment", "ok"),
    [
        ({"os": "Linux"}, True),
        ({"execution_class": "container"}, True),
        ({"execution_class": "native", "execution_class_source": "inferred"}, True),
        ({"execution_class": "native", "execution_class_source": "observed"}, False),
        ({"client_host": {"execution_class": "native"}}, False),
    ],
)
def test_manifest_class_attestation_must_match_the_recorded_bundle(tmp_path, environment, ok):
    bundle = tmp_path / "run.json"
    bundle.write_text(json.dumps({"environment": environment}), encoding="utf-8")
    vr = ValidationResult("test")
    manifest = {"execution_class": "container", "execution_class_evidence": "owner attestation"}
    _validate_manifest_provenance(manifest, bundle, vr)
    assert vr.ok is ok


def _row_count_bundle(status: str, row_statuses: list[str | None], scale_factor: float | None = None) -> dict:
    data = _minimal_bundle()
    data["summary"]["validation"] = status
    if scale_factor is None:
        scale_factor = 100.0 if status == "no_reference" else 1.0
    data["benchmark"]["scale_factor"] = scale_factor
    for index, row in enumerate(data["queries"]):
        row.pop("row_count_validation", None)
        row_status = row_statuses[index] if index < len(row_statuses) else None
        if row_status is not None:
            expected = 5 if row_status == "PASSED" else None
            row["rows"] = 5
            row["row_count_validation"] = {"status": row_status, "expected": expected, "actual": 5}
    return data


class TestValidationStatusVocabulary:
    @staticmethod
    def _validate(data: dict, **flags) -> ValidationResult:
        vr = ValidationResult("test")
        bundle_module._validate_bundle(data, vr, **flags)
        return vr

    def test_passed_with_per_query_evidence_is_accepted(self):
        vr = self._validate(_row_count_bundle("passed", ["PASSED"] * 22))
        assert vr.ok, vr.errors

    @pytest.mark.parametrize("row_statuses", [[], [None] * 22, ["SKIPPED"] * 22])
    def test_new_passed_result_without_per_query_evidence_is_refused(self, row_statuses):
        vr = self._validate(_row_count_bundle("passed", row_statuses))
        assert not vr.ok
        assert any("contradicts the recorded row-count evidence" in e for e in vr.errors)

    def test_stored_passed_results_without_evidence_stay_admitted_on_the_mirror_path(self):
        vr = self._validate(_row_count_bundle("passed", []), allow_partial_validation=True)
        assert vr.ok, vr.errors

    @pytest.mark.parametrize("row_statuses", [[], [None] * 22, ["UNVALIDATED"] * 22])
    @pytest.mark.parametrize("flags", [{}, {"allow_partial_validation": True}])
    def test_no_reference_status_is_admitted_on_both_paths(self, row_statuses, flags):
        vr = self._validate(_row_count_bundle("no_reference", row_statuses), **flags)
        assert vr.ok, vr.errors

    @pytest.mark.parametrize("flags", [{}, {"allow_partial_validation": True}])
    def test_no_reference_with_skipped_rows_is_admitted(self, flags):
        data = _row_count_bundle("no_reference", ["SKIPPED"] * 22)
        for query in data["queries"]:
            query["row_count_validation"]["warning"] = "no row-count reference at this scale factor"
        vr = self._validate(data, **flags)
        assert vr.ok, vr.errors

    def test_no_reference_does_not_excuse_unrelated_skips(self):
        data = _row_count_bundle("no_reference", ["SKIPPED"] * 22)
        for query in data["queries"]:
            query["row_count_validation"]["warning"] = "validation disabled"
        assert not self._validate(data).ok

    @pytest.mark.parametrize("flags", [{}, {"allow_partial_validation": True}])
    def test_no_reference_does_not_excuse_error_rows(self, flags):
        data = _row_count_bundle("no_reference", ["UNVALIDATED"] * 21 + ["ERROR"])
        vr = self._validate(data, **flags)
        assert not vr.ok
        assert any("'no_reference' contradicts" in e for e in vr.errors)

    @pytest.mark.parametrize("flags", [{}, {"allow_partial_validation": True}])
    def test_failed_validation_is_still_refused(self, flags):
        assert not self._validate(_row_count_bundle("failed", ["PASSED"] * 22), **flags).ok

    @pytest.mark.parametrize("flags", [{}, {"allow_partial_validation": True}])
    def test_no_reference_with_a_failed_query_is_refused(self, flags):
        data = _row_count_bundle("no_reference", [])
        data["queries"][0]["status"] = "FAILED"
        data["summary"]["queries"] = {"total": 22, "passed": 21, "failed": 1}
        vr = self._validate(data, **flags)
        assert not vr.ok
        assert any("'no_reference' contradicts" in e for e in vr.errors)

    @pytest.mark.parametrize("flags", [{}, {"allow_partial_validation": True}])
    @pytest.mark.parametrize(("benchmark_id", "scale"), [("tpch", 1.0), ("tpch", 0.01), ("tpcds", 0.1), ("ssb", 10.0)])
    def test_no_reference_is_refused_where_a_reference_exists(self, flags, benchmark_id, scale):
        data = _row_count_bundle("no_reference", [], scale_factor=scale)
        data["benchmark"]["id"] = benchmark_id
        vr = self._validate(data, **flags)
        assert any("contradicts the recorded row-count evidence" in e for e in vr.errors)

    @pytest.mark.parametrize("flags", [{}, {"allow_partial_validation": True}])
    def test_no_reference_is_accepted_where_no_reference_exists(self, flags):
        vr = self._validate(_row_count_bundle("no_reference", [], scale_factor=100.0), **flags)
        assert not any("contradicts the recorded row-count evidence" in e for e in vr.errors)

    @pytest.mark.parametrize("status", ["passed", "no_reference"])
    def test_throughput_stream_completeness_is_checked_for_both_statuses(self, status):
        data = _row_count_bundle(status, ["PASSED"] * 22 if status == "passed" else [])
        data["phases"]["throughput_test"] = {
            "status": "COMPLETED",
            "stream_results": [{"stream_id": 1, "success": True}, {"stream_id": 3, "success": True}],
        }
        vr = self._validate(data)
        assert any("contiguous 1..2" in e for e in vr.errors)

    @pytest.mark.parametrize("phase_status", ["FAILED", "PARTIAL", "NOT_RUN"])
    def test_validation_phase_must_agree_with_no_reference(self, phase_status):
        data = _row_count_bundle("no_reference", [])
        data["phases"]["validation"]["status"] = phase_status
        vr = self._validate(data)
        assert any("contradicts phases.validation.status" in e for e in vr.errors)

    @pytest.mark.parametrize("phase_status", ["PASSED", "NO_REFERENCE"])
    def test_compatible_validation_phase_is_accepted_with_no_reference(self, phase_status):
        data = _row_count_bundle("no_reference", [])
        data["phases"]["validation"]["status"] = phase_status
        assert self._validate(data).ok

    def test_allowlists_admit_no_reference_and_keep_passed_the_clean_status(self):
        assert bundle_module.PUBLIC_CLEAN_VALIDATION_STATUS == "passed"
        assert "no_reference" in bundle_module.PUBLIC_ADMITTED_VALIDATION_STATUSES
        assert "no_reference" in bundle_module.PUBLIC_MIRROR_ALLOWED_VALIDATION_STATUSES
        blocked = {"failed", "not_validated", "uncertain"}
        assert not blocked & bundle_module.PUBLIC_MIRROR_ALLOWED_VALIDATION_STATUSES


class TestTpcdiRequireManifest:
    def _write(self, tmp_path: Path, payload: dict) -> Path:
        bundle = tmp_path / "result.json"
        bundle.write_text(json.dumps(payload), encoding="utf-8")
        manifest = {"bundle_file": bundle.name, "bundle_hash": hashlib.sha256(bundle.read_bytes()).hexdigest()}
        (tmp_path / "result.manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        return bundle

    def test_a_complete_fixture_is_accepted_when_the_status_is_open(self, tmp_path: Path, monkeypatch):
        from tests.fixtures.tpcdi_result import close_tpcdi_status, complete_payload, open_tpcdi_status

        close_tpcdi_status(monkeypatch)
        bundle = self._write(tmp_path, complete_payload())
        assert main([str(bundle), "--require-manifest"]) == 1

        open_tpcdi_status(monkeypatch)

        assert main([str(bundle), "--require-manifest"]) == 0

    def test_a_replaced_method_needs_the_recorded_defect(self, tmp_path: Path, monkeypatch):
        from tests.fixtures.tpcdi_result import complete_payload, open_tpcdi_status

        open_tpcdi_status(monkeypatch)
        payload = complete_payload()
        payload["benchmark"]["tpcdi"]["etl"]["strategies"]["xml"] = "webbed"
        bundle = self._write(tmp_path, payload)

        (refused,) = validate_bundles([bundle], require_manifest=True)
        assert [error for error in refused.errors if "0.6.1 or later" in error] == refused.errors != []

        sidecar = tmp_path / "result.manifest.json"
        manifest = json.loads(sidecar.read_text(encoding="utf-8"))
        manifest["known_defects"] = ["superseded-measurement-method"]
        sidecar.write_text(json.dumps(manifest), encoding="utf-8")

        (held,) = validate_bundles([bundle], require_manifest=True)
        assert held.errors == []

    def test_an_altered_audit_status_is_rejected(self, tmp_path: Path, monkeypatch):
        from tests.fixtures.tpcdi_result import complete_payload, open_tpcdi_status

        open_tpcdi_status(monkeypatch)
        payload = complete_payload()
        payload["benchmark"]["tpcdi"]["audit"]["status"] = "FAILED"
        bundle = self._write(tmp_path, payload)

        assert main([str(bundle), "--require-manifest"]) == 1
        (vr,) = validate_bundles([bundle], require_manifest=True)
        assert any("The audit status 'FAILED' disagrees" in error for error in vr.errors)
