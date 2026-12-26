from __future__ import annotations

import copy
import importlib.util
import json
import os
import subprocess
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from benchbox.cli.app import cli
from benchbox.cli.commands.submit import _stage_submission_bundle
from benchbox.core.publishing.admission import publish_admission
from benchbox.core.publishing.bundle_publisher import BundlePublisher
from benchbox.core.results import corpus_rule, subscale_policy
from benchbox.core.results.anonymization import AnonymizationConfig, AnonymizationManager
from benchbox.core.results.bundle_json_schema import build_result_bundle_schema
from benchbox.core.results.database import ResultDatabase
from benchbox.core.results.loader import ResultLoadError, load_result_file
from benchbox.core.results.result_outcome import facts_for_result, facts_from_json, facts_to_json
from benchbox.core.results.schema import SchemaV2Validator, build_result_payload
from benchbox.core.results.submit_classification import classify_result_path
from benchbox.core.results.tpcdi_audit import tpcdi_bundle_view
from benchbox.core.tpcdi.platform_profile import profile_for
from benchbox.core.tpcdi.result_block import _etl_evidence
from benchbox.validation.bundle import validate_bundles
from tests.fixtures.tpcdi_result import (
    as_polars_dataframe,
    close_tpcdi_status,
    complete_payload,
    interval_after_update_schedule,
    interval_schedule,
    late_boundary_schedule,
    open_rule_data,
    open_tpcdi_status,
    retried_schedule,
    scheduled_payload,
)

pytestmark = [pytest.mark.unit, pytest.mark.medium, pytest.mark.tpcdi]

AUDIT_TESTS = sum(len(batches) for batches in corpus_rule.load_data()["tpcdi_audit"]["tests"].values())


def _block(payload: dict[str, Any]) -> dict[str, Any]:
    return payload["benchmark"]["tpcdi"]


def _unknown_audit_role(payload: dict[str, Any]) -> None:
    _block(payload)["audit"]["engine"] = "private-engine"


def _wrong_audit_role(payload: dict[str, Any]) -> None:
    _block(payload)["audit"]["engine"] = "duckdb-export"
    payload.setdefault("execution", {})["mode"] = "sql"


def _wrong_audit_mode(payload: dict[str, Any]) -> None:
    payload.setdefault("execution", {})["mode"] = "dataframe"


def _wrong_config_mode(payload: dict[str, Any]) -> None:
    payload.setdefault("execution", {})["mode"] = "sql"
    payload.setdefault("config", {})["mode"] = "dataframe"


def _wrong_substitution_token(payload: dict[str, Any]) -> None:
    _block(payload)["audit"]["substitutions"][0]["token"] = "FROM OTHER TABLE"


def _wrong_substitution_count(payload: dict[str, Any]) -> None:
    _block(payload)["audit"]["substitutions"][0]["occurrences"] -= 1


def _wrong_substitution_replacement(payload: dict[str, Any]) -> None:
    _block(payload)["audit"]["substitutions"][0]["replacement"] = "FROM real_table"


def _extra_substitution(payload: dict[str, Any]) -> None:
    substitutions = _block(payload)["audit"]["substitutions"]
    substitutions.append(dict(substitutions[0]))


def _missing_substitution(payload: dict[str, Any]) -> None:
    _block(payload)["audit"]["substitutions"].clear()


def _drop_block(payload: dict[str, Any]) -> None:
    del payload["benchmark"]["tpcdi"]


def _audit_rows(payload: dict[str, Any]) -> list[dict[str, Any]]:
    return _block(payload)["audit"]["tests"]


def _fail_audit(payload: dict[str, Any]) -> None:
    audit = _block(payload)["audit"]
    row = next(row for row in _audit_rows(payload) if row["test"] == "DimTrade row count")
    row["result"] = "Not OK"
    audit.update(tests_ok=audit["tests_total"] - 1, failed=["DimTrade row count"], status="FAILED")


def _exclude_a_test(payload: dict[str, Any]) -> None:
    _block(payload)["audit"]["excluded"] = ["Audit table sources"]


def _no_tests(payload: dict[str, Any]) -> None:
    _block(payload)["audit"].update(tests_total=0, tests_ok=0, tests=[])


def _truncate_audit(payload: dict[str, Any]) -> None:
    audit = _block(payload)["audit"]
    audit["tests"] = [row for row in audit["tests"] if row["test"] == "DimTrade row count" and row["batch"] == 1]
    audit.update(tests_total=1, tests_ok=1)


def _add_unknown_test(payload: dict[str, Any]) -> None:
    audit = _block(payload)["audit"]
    audit["tests"].append(
        {"test": "Invented test", "batch": None, "result": "OK", "description": "", "evaluable": True}
    )
    audit.update(tests_total=audit["tests_total"] + 1, tests_ok=audit["tests_ok"] + 1)


def _duplicate_test(payload: dict[str, Any]) -> None:
    audit = _block(payload)["audit"]
    rows = audit["tests"]
    duplicate = next(row for row in rows if row["test"] == "DimTrade row count" and row["batch"] == 2)
    replaced = next(index for index, row in enumerate(rows) if row["test"] == "Audit table sources")
    rows[replaced] = dict(duplicate)


def _drop_message_batch_zero(payload: dict[str, Any]) -> None:
    audit = _block(payload)["audit"]
    audit["tests"] = [
        row for row in audit["tests"] if (row["test"], row["batch"]) != ("DImessages validation reports", 0)
    ]
    audit.update(tests_total=len(audit["tests"]), tests_ok=len(audit["tests"]))


def _hide_failed_detail(payload: dict[str, Any]) -> None:
    _audit_rows(payload)[0]["result"] = "Not OK"


def _foreign_audit_sql(payload: dict[str, Any]) -> None:
    _block(payload)["audit"]["sql_sha256"] = "f" * 64


def _alter_audit_status(payload: dict[str, Any]) -> None:
    _block(payload)["audit"]["status"] = "FAILED"


def _claim_ok_over_failures(payload: dict[str, Any]) -> None:
    _block(payload)["audit"].update(tests_ok=0, failed=["DimTrade row count"])


def _missing_visibility(payload: dict[str, Any]) -> None:
    _block(payload)["visibility"]["missing"] = ["no Visibility_2 ran before the end of the second incremental update"]


def _late_visibility(payload: dict[str, Any]) -> None:
    visibility = _block(payload)["visibility"]
    gap = {"from": "a", "to": "b", "seconds": 99.0, "late": True}
    visibility["late"] = [gap]
    visibility["gaps"].append(gap)


def _unflagged_late_gap(payload: dict[str, Any]) -> None:
    _block(payload)["visibility"]["gaps"].append({"from": "a", "to": "b", "seconds": 66.0, "late": False})


def _gap_marked_late(payload: dict[str, Any]) -> None:
    gap = _block(payload)["visibility"]["gaps"][0]
    gap["late"] = True


def _failed_visibility_query(payload: dict[str, Any]) -> None:
    _block(payload)["visibility"]["executions"][0]["error"] = "boom"


def _no_audit_visibility(payload: dict[str, Any]) -> None:
    executions = _block(payload)["visibility"]["executions"]
    executions[:] = [execution for execution in executions if execution["trigger"] != "audit"]


def _slow_first_update(payload: dict[str, Any]) -> None:
    _block(payload)["timing"]["reported_seconds"]["ei1"] = 3601


def _slow_second_update(payload: dict[str, Any]) -> None:
    _block(payload)["timing"]["reported_seconds"]["ei2"] = 3600.5


def _flagged_update(payload: dict[str, Any]) -> None:
    _block(payload)["validity"]["incremental_updates"][0]["over_limit"] = True


def _changed_staging(payload: dict[str, Any]) -> None:
    _block(payload)["source"]["staging_unchanged"] = False


def _no_generation_hash(payload: dict[str, Any]) -> None:
    del payload["benchmark"]["data_generation_hash"]


def _invalid_run(payload: dict[str, Any]) -> None:
    _block(payload)["validity"].update(valid=False, reasons=["a reason"])


def _no_metric(payload: dict[str, Any]) -> None:
    del payload["summary"]["tpc_metrics"]["tpc_di_rps"]


def _zero_throughput(payload: dict[str, Any]) -> None:
    payload["summary"]["tpc_metrics"]["th"] = 0


def _float_rps(payload: dict[str, Any]) -> None:
    payload["summary"]["tpc_metrics"]["tpc_di_rps"] = 2501.5


def _inflated_rps(payload: dict[str, Any]) -> None:
    payload["summary"]["tpc_metrics"]["tpc_di_rps"] += 1


def _inflated_throughput(payload: dict[str, Any]) -> None:
    payload["summary"]["tpc_metrics"]["ti2"] *= 2


def _shortened_reported_time(payload: dict[str, Any]) -> None:
    _block(payload)["timing"]["reported_seconds"]["eh"] -= 1


def _inflated_row_count(payload: dict[str, Any]) -> None:
    _block(payload)["row_counts"]["rh"] *= 4


def _missing_timed_row(payload: dict[str, Any]) -> None:
    payload["queries"] = [row for row in payload["queries"] if row["id"] != "TDI_INCREMENTAL_2"]


def _altered_label(payload: dict[str, Any]) -> None:
    _block(payload)["label"] = "Derived from TPC-DI."


def _visibility(payload: dict[str, Any]) -> dict[str, Any]:
    return _block(payload)["visibility"]


def _renamed_gap_endpoint(payload: dict[str, Any]) -> None:
    _visibility(payload)["gaps"][0]["to"] = "renamed"


def _missing_during_update_visibility_2(payload: dict[str, Any]) -> None:
    visibility = _visibility(payload)
    visibility["executions"].pop(1)
    first, before, after = visibility["gaps"]
    visibility["gaps"] = [first, dict(before, to=after["to"], seconds=before["seconds"] + after["seconds"])]


def _duplicate_phase_start(payload: dict[str, Any]) -> None:
    _visibility(payload)["executions"][1].update(kind="Visibility_1", trigger="phase_start")


def _early_boundary_query(payload: dict[str, Any]) -> None:
    visibility = _visibility(payload)
    boundary = visibility["executions"][1]
    boundary["start_monotonic_seconds"] -= 2.0
    boundary["end_monotonic_seconds"] -= 2.0
    boundary["seconds"] = boundary["end_monotonic_seconds"] - boundary["start_monotonic_seconds"]
    visibility["gaps"][1]["seconds"] -= 2.0
    visibility["gaps"][2]["seconds"] += 2.0


def _negative_endpoint_gap(payload: dict[str, Any]) -> None:
    gaps = _visibility(payload)["gaps"]
    gaps[0]["seconds"] += gaps[-1]["seconds"] + 1.0
    gaps[-1]["seconds"] = -1.0


def _early_interval_after_boundary(payload: dict[str, Any]) -> None:
    payload.update(scheduled_payload(interval_schedule, 130.0, 95.0))
    visibility = _visibility(payload)
    interval = visibility["executions"][-2]
    interval["start_monotonic_seconds"] -= 10
    interval["end_monotonic_seconds"] -= 10
    interval["seconds"] = interval["end_monotonic_seconds"] - interval["start_monotonic_seconds"]
    visibility["gaps"][-2]["seconds"] -= 10
    visibility["gaps"][-1]["seconds"] += 10


def _foreign_interval(payload: dict[str, Any]) -> None:
    _visibility(payload)["interval_seconds"] = 600.0


def _foreign_lateness(payload: dict[str, Any]) -> None:
    _visibility(payload)["allowed_lateness_seconds"] = 500.0


def _shortened_gap(payload: dict[str, Any]) -> None:
    _visibility(payload)["gaps"][1]["seconds"] = 5.0


def _deleted_boundary(payload: dict[str, Any]) -> None:
    executions = _visibility(payload)["executions"]
    executions[:] = [execution for execution in executions if execution["trigger"] != "boundary"]


def _early_audit_query(payload: dict[str, Any]) -> None:
    execution = _visibility(payload)["executions"][2]
    execution["start_monotonic_seconds"] = 15.0
    execution["end_monotonic_seconds"] = 15.1
    execution["seconds"] = 15.1 - 15.0
    _visibility(payload)["executions"].sort(key=lambda item: item["start_monotonic_seconds"])


def _edited_execution_seconds(payload: dict[str, Any]) -> None:
    _visibility(payload)["executions"][1]["seconds"] = 5.0


def _unordered_executions(payload: dict[str, Any]) -> None:
    executions = _visibility(payload)["executions"]
    executions[0], executions[1] = executions[1], executions[0]


def _foreign_trigger(payload: dict[str, Any]) -> None:
    _visibility(payload)["executions"][1]["trigger"] = "manual"


def _unlisted_update_query(payload: dict[str, Any]) -> None:
    executions = _visibility(payload)["executions"]
    extra = dict(executions[1], trigger="interval", start_monotonic_seconds=25.0, end_monotonic_seconds=25.1)
    extra["seconds"] = 25.1 - 25.0
    executions.insert(2, extra)


def _second_audit_query(payload: dict[str, Any]) -> None:
    executions = _visibility(payload)["executions"]
    executions.append(dict(executions[-1], start_monotonic_seconds=32.0, end_monotonic_seconds=32.1, seconds=0.1))


def _halved_historical_row(payload: dict[str, Any]) -> None:
    next(row for row in payload["queries"] if row["id"] == "TDI_HISTORICAL")["ms"] /= 2


def _extra_query_row(payload: dict[str, Any]) -> None:
    payload["queries"].append(dict(payload["queries"][0], id="Q1"))


def _duplicate_timed_row(payload: dict[str, Any]) -> None:
    payload["queries"].append(dict(payload["queries"][0]))


def _failed_timed_row(payload: dict[str, Any]) -> None:
    payload["queries"][1]["status"] = "FAILED"


def _emptied_update_records(payload: dict[str, Any]) -> None:
    _block(payload)["validity"]["incremental_updates"] = []


def _flipped_below_target(payload: dict[str, Any]) -> None:
    timing = _block(payload)["timing"]
    timing["below_1800_seconds"] = not timing["below_1800_seconds"]


def _consistently_shortened_second_update(payload: dict[str, Any]) -> None:
    block = _block(payload)
    block["timing"]["monotonic_seconds"]["ei2"] = 9.0
    block["timing"]["reported_seconds"]["ei2"] = 9.0
    block["validity"]["incremental_updates"][1].update(elapsed_seconds=9.0, reported_seconds=9.0)
    next(row for row in payload["queries"] if row["id"] == "TDI_INCREMENTAL_2")["ms"] = 9000.0
    counts = block["row_counts"]
    reported = block["timing"]["reported_seconds"]
    tenths = [corpus_rule.tpcdi_reported_tenths(reported[key]) for key in ("eh", "ei1", "ei2")]
    th, ti1, ti2, rps = corpus_rule.tpcdi_throughputs([counts["rh"], counts["ri1"], counts["ri2"]], tenths)
    payload["summary"]["tpc_metrics"].update(th=float(th), ti1=float(ti1), ti2=float(ti2), tpc_di_rps=rps)


def _relabelled_as_scale_ten(payload: dict[str, Any]) -> None:
    payload["benchmark"]["scale_factor"] = 10


def _relabelled_as_scale_five(payload: dict[str, Any]) -> None:
    payload["benchmark"]["scale_factor"] = 5


def _edited_historical_rows(payload: dict[str, Any]) -> None:
    _block(payload)["row_counts"]["rh"] += 1


def _edited_report_hash(payload: dict[str, Any]) -> None:
    _block(payload)["source"]["report_sha256"] = "0" * 64


def _edited_tools_hash(payload: dict[str, Any]) -> None:
    _block(payload)["source"]["tools_sha256"] = "0" * 64


def _manual_provider(payload: dict[str, Any]) -> None:
    _block(payload)["source"]["provider"] = "manual"


def _unregistered_modification(payload: dict[str, Any]) -> None:
    _block(payload)["audit"]["approved_modifications"] = ["ghost"]


def _repeated_modification(payload: dict[str, Any]) -> None:
    _block(payload)["audit"]["approved_modifications"] = ["ghost", "ghost"]


def _modifications_not_a_list(payload: dict[str, Any]) -> None:
    _block(payload)["audit"]["approved_modifications"] = "none"


def _old_schema(payload: dict[str, Any]) -> None:
    payload["version"] = payload["result_schema_version"] = "2.6"


BROKEN: dict[str, tuple[Callable[[dict[str, Any]], None], str]] = {
    "missing ETL provenance": (lambda p: _block(p).pop("etl"), "The ETL provenance is missing or incomplete."),
    "invalid ETL digest": (
        lambda p: _block(p)["etl"].update(sql_sha256="invalid"),
        "The ETL provenance is missing or incomplete.",
    ),
    "ETL platform disagrees with the result platform": (
        lambda p: _block(p)["etl"].update(platform="otherengine"),
        "The ETL provenance does not match the shipped TPC-DI profile.",
    ),
    "non-string ETL platform": (
        lambda p: _block(p)["etl"].update(platform=7),
        "The ETL provenance does not match the shipped TPC-DI profile.",
    ),
    "missing answer key": (
        lambda p: _block(p).pop("answer_key"),
        "The answer-key defects or corrections are missing or incomplete.",
    ),
    "missing correction list": (
        lambda p: _block(p)["answer_key"].pop("corrections"),
        "The answer-key defects or corrections are missing or incomplete.",
    ),
    "unknown audit role": (_unknown_audit_role, "The audit engine is not a known TPC-DI audit role."),
    "wrong audit role": (_wrong_audit_role, "The audit engine role does not match the run mode."),
    "wrong audit mode": (_wrong_audit_mode, "The audit engine role does not match the run mode."),
    "wrong config mode": (_wrong_config_mode, "The audit engine role does not match the run mode."),
    "wrong substitution token": (
        _wrong_substitution_token,
        "The audit substitutions do not match the shipped TPC-DI audit SQL pre-steps.",
    ),
    "wrong substitution count": (
        _wrong_substitution_count,
        "The audit substitutions do not match the shipped TPC-DI audit SQL pre-steps.",
    ),
    "wrong substitution replacement": (
        _wrong_substitution_replacement,
        "The audit substitutions do not match the shipped TPC-DI audit SQL pre-steps.",
    ),
    "extra substitution": (
        _extra_substitution,
        "The audit substitutions do not match the shipped TPC-DI audit SQL pre-steps.",
    ),
    "missing substitution": (
        _missing_substitution,
        "The audit substitutions do not match the shipped TPC-DI audit SQL pre-steps.",
    ),
    "missing block": (_drop_block, corpus_rule.TPCDI_RESULT_BLOCK_MISSING),
    "failed audit": (_fail_audit, f"The audit passed {AUDIT_TESTS - 1} of {AUDIT_TESTS} tests."),
    "failed test names": (_fail_audit, "The audit has failed tests: DimTrade row count."),
    "excluded test": (_exclude_a_test, "The audit excluded tests: Audit table sources."),
    "no tests": (_no_tests, "The audit ran no tests."),
    "truncated audit": (
        _truncate_audit,
        f"The audit is missing {AUDIT_TESTS - 1} of the {AUDIT_TESTS} tests in the appendix SQL: "
        "Audit table batches, Audit table sources, Batch joined row count: FactCashBalances (batch 1), "
        "Batch joined row count: FactCashBalances (batch 2), Batch joined row count: FactCashBalances (batch 3) "
        f"and {AUDIT_TESTS - 6} more.",
    ),
    "unknown audit test": (_add_unknown_test, "The audit has tests the appendix SQL does not define: Invented test."),
    "duplicated audit test": (_duplicate_test, "The audit repeats tests: DimTrade row count (batch 2)."),
    "missing message batch": (
        _drop_message_batch_zero,
        f"The audit is missing 1 of the {AUDIT_TESTS} tests in the appendix SQL: DImessages validation reports (batch 0).",
    ),
    "hidden failed detail": (_hide_failed_detail, "The audit test counts do not match the test details."),
    "foreign audit sql": (_foreign_audit_sql, "The audit SQL is not the shipped TPC-DI audit SQL."),
    "altered audit status": (_alter_audit_status, "The audit status 'FAILED' disagrees with the recorded test counts."),
    "claimed ok over failures": (
        _claim_ok_over_failures,
        "The audit status 'OK' disagrees with the recorded test counts.",
    ),
    "missing visibility": (_missing_visibility, "Visibility evidence has 1 missing entries."),
    "late visibility": (_late_visibility, "Visibility evidence has 1 late entries."),
    "unflagged late gap": (_unflagged_late_gap, "The visibility gap from a to b is over 65 s."),
    "gap marked late": (
        _gap_marked_late,
        "The visibility gap from incremental update 1 start to Visibility_1 #1 (phase_start) is marked late.",
    ),
    "failed visibility query": (_failed_visibility_query, "A visibility query failed."),
    "no audit visibility": (_no_audit_visibility, "No visibility query ran in the audit phase."),
    "renamed gap endpoint": (
        _renamed_gap_endpoint,
        "The visibility gap 1 labels do not match the recorded executions.",
    ),
    "missing during-update Visibility_2": (
        _missing_during_update_visibility_2,
        "No Visibility_2 query ran during the incremental updates.",
    ),
    "duplicate phase start": (
        _duplicate_phase_start,
        "The visibility evidence does not show exactly one phase-start Visibility_1 query.",
    ),
    "early boundary visibility": (
        _early_boundary_query,
        "A boundary visibility query started before the first incremental update ended.",
    ),
    "negative endpoint gap": (_negative_endpoint_gap, "A visibility gap has a negative duration."),
    "interval before reset timer": (
        _early_interval_after_boundary,
        "An interval visibility query started before the next interval was due.",
    ),
    "slow first update": (_slow_first_update, "The first incremental update took 3601 s, over the 3600 s limit."),
    "slow second update": (_slow_second_update, "The second incremental update took 3600.5 s, over the 3600 s limit."),
    "flagged update": (_flagged_update, "The incremental update for BatchID 2 is over the 3600 s limit."),
    "changed staging": (_changed_staging, "The DIGen staging files were not shown unchanged after loading."),
    "no generation hash": (_no_generation_hash, "The data generation hash is missing."),
    "invalid run": (_invalid_run, "The run is not valid: a reason"),
    "no metric": (_no_metric, "The metric tpc_di_rps is missing or not a positive integer."),
    "float metric": (_float_rps, "The metric tpc_di_rps is missing or not a positive integer."),
    "zero throughput": (_zero_throughput, "The metric th is missing or not positive."),
    "inflated metric": (_inflated_rps, "The metric tpc_di_rps does not follow from the row counts and reported times."),
    "inflated throughput": (
        _inflated_throughput,
        "The metric ti2 does not follow from the row counts and reported times.",
    ),
    "shortened reported time": (
        _shortened_reported_time,
        "The reported time eh is not its measured time rounded up to 0.1 s.",
    ),
    "inflated row count": (
        _inflated_row_count,
        "The metric tpc_di_rps does not follow from the row counts and reported times.",
    ),
    "missing timed row": (_missing_timed_row, "The timed query rows are missing: TDI_INCREMENTAL_2."),
    "altered label": (_altered_label, "The result label is not the TPC-DI derived-result label."),
    "foreign visibility interval": (
        _foreign_interval,
        "The visibility interval does not match the 60 s reference.",
    ),
    "foreign visibility lateness": (
        _foreign_lateness,
        "The visibility allowed lateness does not match the 5 s reference.",
    ),
    "shortened visibility gap": (_shortened_gap, "The visibility gap 2 does not match the execution start times."),
    "deleted boundary query": (_deleted_boundary, "The visibility gaps do not match the recorded executions."),
    "early audit query": (
        _early_audit_query,
        "The audit-phase visibility query did not start after the updates and other queries ended.",
    ),
    "edited execution seconds": (
        _edited_execution_seconds,
        "A visibility execution's seconds do not match its start and end.",
    ),
    "unordered executions": (_unordered_executions, "The visibility executions are not in start order."),
    "foreign trigger": (
        _foreign_trigger,
        "A visibility execution has a kind and trigger the runner does not produce: ('Visibility_2', 'manual').",
    ),
    "unlisted update query": (
        _unlisted_update_query,
        "A visibility query counted after the incremental updates started before they ended.",
    ),
    "second audit query": (
        _second_audit_query,
        "The visibility evidence does not show exactly one successful audit-phase query.",
    ),
    "halved historical row": (
        _halved_historical_row,
        "The timed row TDI_HISTORICAL does not match its measured time, status or run type.",
    ),
    "extra query row": (_extra_query_row, "The query rows are not exactly the three timed rows: unexpected Q1."),
    "duplicate timed row": (
        _duplicate_timed_row,
        "The query rows are not exactly the three timed rows: repeated TDI_HISTORICAL.",
    ),
    "failed timed row": (
        _failed_timed_row,
        "The timed row TDI_INCREMENTAL_1 does not match its measured time, status or run type.",
    ),
    "emptied update records": (
        _emptied_update_records,
        "The validity incremental update records do not match the measured and reported times.",
    ),
    "flipped below target": (
        _flipped_below_target,
        "The below-1800-seconds flag does not match the reported update times.",
    ),
    "consistently shortened update": (
        _consistently_shortened_second_update,
        "The visibility span does not match the measured incremental update times.",
    ),
    "relabelled as scale ten": (
        _relabelled_as_scale_ten,
        "The DIGen report hash is the reference for scale factor 3.0, not this scale factor.",
    ),
    "relabelled as scale five": (
        _relabelled_as_scale_five,
        "The DIGen report hash does not match the reference for scale factor 5.0.",
    ),
    "edited historical rows": (
        _edited_historical_rows,
        "The source row counts do not match the reference for scale factor 3.0.",
    ),
    "edited report hash": (
        _edited_report_hash,
        "The DIGen report hash does not match the reference for scale factor 3.0.",
    ),
    "edited tools hash": (_edited_tools_hash, "The DIGen tools hash and versions do not match the reference."),
    "manual provider": (_manual_provider, "The data source provider 'manual' is not one BenchBox accepts."),
    "unregistered modification": (
        _unregistered_modification,
        "The audit names modifications that are not in the approved registry: ghost.",
    ),
    "repeated modification": (_repeated_modification, "The audit repeats approved modifications: ghost."),
    "modifications not a list": (
        _modifications_not_a_list,
        "The audit approved modifications are missing or not a list.",
    ),
    "old schema": (_old_schema, "The benchmark.tpcdi block requires result schema version 2.10 or later."),
}


def _write(tmp_path: Path, payload: dict[str, Any], name: str = "result.json") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _load(tmp_path: Path, payload: dict[str, Any]) -> Any:
    return load_result_file(_write(tmp_path, payload))[0]


@pytest.mark.parametrize(
    ("scale", "audit_fails", "refusal", "state"),
    [
        (0.01, False, corpus_rule.CLASS_SUBSCALE, "unofficial"),
        (3, False, corpus_rule.TPCDI_DIGEST_NOT_ACCEPTED, "schema_violation"),
        (0.01, True, f"The audit passed {AUDIT_TESTS - 1} of {AUDIT_TESTS} tests.", "schema_violation"),
    ],
)
def test_an_unaccepted_digest_only_refuses_what_could_be_published(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scale: float, audit_fails: bool, refusal: str, state: str
) -> None:
    open_tpcdi_status(monkeypatch)
    payload = complete_payload(scale)
    _block(payload)["etl"]["sql_sha256"] = "0" * 64
    if audit_fails:
        _fail_audit(payload)

    assert corpus_rule.tpcdi_public_refusal(payload) == refusal
    assert classify_result_path(_write(tmp_path, payload)).value == state


def test_an_unaccepted_digest_is_reported_beside_another_provenance_mismatch() -> None:
    payload = complete_payload(0.01)
    _block(payload)["etl"].update(sql_sha256="0" * 64, base="otherbase@0000000")

    assert corpus_rule.tpcdi_evidence_problems(payload) == (
        "The ETL provenance does not match the shipped TPC-DI profile.",
        corpus_rule.TPCDI_DIGEST_NOT_ACCEPTED,
    )


def test_a_complete_bundle_has_no_problems() -> None:
    assert corpus_rule.tpcdi_evidence_problems(complete_payload()) == ()


def test_an_etl_platform_naming_the_result_platform_has_no_problems() -> None:
    payload = complete_payload()
    _block(payload)["etl"]["platform"] = payload["platform"]["name"]
    assert corpus_rule.tpcdi_evidence_problems(payload) == ()


def test_a_doris_result_named_apache_doris_has_no_problems() -> None:
    rule = corpus_rule.load_data()
    payload = complete_payload()
    payload["platform"]["name"] = "Apache Doris"
    etl, audit, key = _block(payload)["etl"], _block(payload)["audit"], "doris:sql"
    etl["platform"] = "doris"
    etl["strategies"] = dict(rule["tpcdi_etl"]["accepted_strategies"][key][-1])
    etl["sql_sha256"] = rule["tpcdi_etl"]["accepted_sql_sha256"][key][-1]
    audit["approved_modifications"] = list(rule["tpcdi_audit"]["approved_modifications"][key])
    audit["executed_sql_sha256"] = rule["tpcdi_audit"]["executed_sql_sha256_by_platform"][key][-1]
    assert corpus_rule.tpcdi_evidence_problems(payload) == ()


def test_dataframe_evidence_accepts_the_export_audit_role(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    open_tpcdi_status(monkeypatch)
    payload = as_polars_dataframe(complete_payload())
    assert corpus_rule.tpcdi_evidence_problems(payload) == ()
    result = _load(tmp_path, payload)
    assert result.validation_status.upper() == "PASSED"
    assert publish_admission(result, "community").allowed
    result.platform_info = {**result.platform_info, "execution_mode": "sql"}
    assert result.validation_status == "NOT_VALIDATED"
    assert not publish_admission(result, "community").allowed


@pytest.mark.parametrize("status", ["passed", " passed ", {"status": "passed"}])
def test_platform_mode_conflict_refuses_submission(tmp_path: Path, status: Any) -> None:
    payload = complete_payload()
    payload["summary"]["validation"] = status
    payload.setdefault("config", {})["mode"] = "sql"
    payload["platform"].setdefault("config", {})["execution_mode"] = "dataframe"
    assert "The audit engine role does not match the run mode." in corpus_rule.tpcdi_evidence_problems(payload)
    result = _load(tmp_path, payload)
    assert result.validation_status == "NOT_VALIDATED"
    assert not publish_admission(result, "community").allowed


def test_missing_mode_cannot_establish_a_sql_audit_role() -> None:
    payload = complete_payload()
    for section in (payload["execution"], payload["config"], payload["platform"]["config"]):
        section.pop("mode", None)
        section.pop("execution_mode", None)
    assert "The audit engine role does not match the run mode." in corpus_rule.tpcdi_evidence_problems(payload)


def test_failed_validation_phase_prevents_admission(tmp_path: Path) -> None:
    payload = complete_payload()
    payload["phases"]["validation"]["status"] = "FAILED"
    problems = corpus_rule.tpcdi_evidence_problems(payload)
    assert "summary.validation='passed' contradicts phases.validation.status='failed'" in problems
    assert _load(tmp_path, payload).validation_status == "NOT_VALIDATED"


@pytest.mark.parametrize("status", ["FAILED", "NOT_RUN", None])
def test_incomplete_power_phase_cannot_rank(tmp_path: Path, status: str | None) -> None:
    payload = complete_payload()
    payload["phases"]["power_test"]["status"] = status
    facts = corpus_rule.facts_from_result(payload)
    assert facts.validation_failed
    assert not corpus_rule.derive_outcome(facts).public_admission
    assert not validate_bundles([_write(tmp_path, payload)], allow_partial_validation=True)[0].ok


def test_mirror_requires_a_tpcdi_pass(tmp_path: Path) -> None:
    payload = complete_payload()
    payload["summary"]["validation"] = "no_reference"
    checked = validate_bundles([_write(tmp_path, payload)], allow_partial_validation=True)
    assert "result admission is refused: failed_validation" in checked[0].errors


@pytest.mark.parametrize("verdict", [None, "unknown verdict"])
def test_unrecorded_pass_cannot_clear_failed_phase(verdict: Any) -> None:
    payload = complete_payload()
    payload["summary"]["validation"] = verdict
    payload["phases"]["validation"]["status"] = "FAILED"
    assert corpus_rule.facts_from_result(payload).validation_failed


@pytest.mark.parametrize("scale", [0, -4, float("nan"), float("inf")])
def test_invalid_scale_is_not_an_unranked_result(scale: float) -> None:
    payload = complete_payload(4)
    payload["benchmark"]["scale_factor"] = scale
    assert "The scale factor must be finite and positive." in corpus_rule.tpcdi_evidence_problems(payload)


@pytest.mark.parametrize("digest", [None, "x" * 64])
def test_unreferenced_scale_still_requires_a_report_hash(digest: Any) -> None:
    payload = complete_payload(10)
    _block(payload)["source"]["report_sha256"] = digest
    assert "The DIGen report SHA-256 digest is missing or malformed." in corpus_rule.tpcdi_evidence_problems(payload)


def test_seed_and_submission_bundles_retain_complete_audit_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    open_tpcdi_status(monkeypatch)
    salt = "tpcdi-test-salt"
    monkeypatch.setenv("BENCHBOX_MACHINE_ID_SALT", salt)
    source = _write(tmp_path, complete_payload())

    seed_dir = tmp_path / "seed"
    env = {k: v for k, v in os.environ.items() if k not in {"GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY", "SEED_STATUS_FILE"}}
    subprocess.run(
        [sys.executable, "-m", "scripts.stage_seed_corpus_bundle", str(source), str(seed_dir)], check=True, env=env
    )
    submission_dir = tmp_path / "submission"
    submission_dir.mkdir()
    manager = AnonymizationManager(AnonymizationConfig(machine_id_salt=salt))
    submission, _ = _stage_submission_bundle(source, [], manager, submission_dir)

    for artifact in (seed_dir / source.name, submission):
        data = json.loads(artifact.read_text(encoding="utf-8"))
        assert data["export"]["anonymized"] is True
        assert corpus_rule.tpcdi_evidence_problems(data) == ()

    changed = complete_payload()
    changed["benchmark"]["id"] = "t://p:c@di"
    rejected_dir = tmp_path / "refused"
    attempt = subprocess.run(
        [sys.executable, "-m", "scripts.stage_seed_corpus_bundle", str(_write(tmp_path, changed)), str(rejected_dir)],
        capture_output=True,
        text=True,
        env=env,
    )
    assert attempt.returncode != 0
    assert "Anonymized bundle is not eligible" in attempt.stderr
    assert not rejected_dir.exists()


def test_live_mode_edit_cannot_reuse_loaded_pass(tmp_path: Path) -> None:
    result = _load(tmp_path, complete_payload())
    assert publish_admission(result, "community").allowed
    result.execution_context["mode"] = "dataframe"
    assert not publish_admission(result, "community").allowed


def test_failed_query_summary_is_not_a_stored_pass(tmp_path: Path) -> None:
    payload = complete_payload()
    payload["summary"]["queries"]["failed"] = 1
    result = _load(tmp_path, payload)
    database = ResultDatabase(tmp_path / "results.db")
    database.store_result(result, data=payload)
    stored = database.get_result(result.execution_id)
    assert stored is not None and stored.validation_status == "NOT_VALIDATED"


def test_alias_keeps_rates_through_anonymized_export(tmp_path: Path) -> None:
    from benchbox.core.results.schema import build_result_payload

    payload = complete_payload()
    payload["benchmark"]["id"] = "tpc_di"
    manager = AnonymizationManager(AnonymizationConfig(machine_id_salt="tpcdi-test-salt"))
    public = manager.anonymize_result_payload(build_result_payload(_load(tmp_path, payload)))
    restored = _load(tmp_path, public)
    assert restored.tpcdi_metrics == payload["summary"]["tpc_metrics"]
    assert restored.validation_status.upper() == "PASSED"


def test_direct_publisher_requires_a_tpcdi_pass(tmp_path: Path) -> None:
    payload = complete_payload()
    payload["summary"]["validation"] = "no_reference"
    published = tmp_path / "published"
    receipt = BundlePublisher(published).publish(_write(tmp_path, payload))
    assert not receipt.success
    assert not published.exists()


NOT_STANDARD = "The ETL read a tuned copy of the source files; the run is not a standard TPC-DI result."


def _laid_out_payload() -> dict[str, Any]:
    payload = complete_payload()
    _block(payload)["source"]["input_layout"] = {
        "request": "sort=Trade.t_id,parts=4",
        "preparation_seconds": 0.5,
        "size_bytes": 1024,
    }
    return payload


def test_a_laid_out_run_cannot_be_published(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    open_tpcdi_status(monkeypatch)
    published = tmp_path / "published"

    assert validate_bundles([_write(tmp_path, _laid_out_payload())])[0].errors == [NOT_STANDARD]
    assert not BundlePublisher(published).publish(_write(tmp_path, _laid_out_payload())).success
    assert not published.exists()


def test_a_laid_out_run_is_not_ranked() -> None:
    facts = corpus_rule.facts_from_result(_laid_out_payload())

    outcome = corpus_rule.derive_outcome(facts, data=open_rule_data())

    assert (outcome.lanes, outcome.public_admission, outcome.maintainer_admission) == ((), False, False)


def test_a_laid_out_run_does_not_qualify(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    open_tpcdi_status(monkeypatch)
    script = Path(__file__).parents[4] / "scripts" / "tpcdi" / "check_subscale_result.py"
    spec = importlib.util.spec_from_file_location("check_subscale_result", script)
    assert spec is not None and spec.loader is not None
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)
    (tmp_path / "results").mkdir()
    result = tmp_path / "results" / "result.json"
    payload = complete_payload(0.01)
    result.write_text(json.dumps(payload), encoding="utf-8")
    assert gate.main(str(tmp_path)) == 0
    _block(payload)["source"]["input_layout"] = _block(_laid_out_payload())["source"]["input_layout"]
    result.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(AssertionError, match="tuned copy of the source files"):
        gate.main(str(tmp_path))


def test_foreign_benchmark_cannot_carry_a_tpcdi_block(tmp_path: Path) -> None:
    from benchbox.core.results.integrity_validator import ResultIntegrityValidator

    payload = complete_payload()
    payload["benchmark"].update(id="h2odb", name="H2ODB")
    problem = "The benchmark ID does not identify the TPC-DI evidence."
    assert problem in validate_bundles([_write(tmp_path, payload)])[0].errors
    report = ResultIntegrityValidator().validate(payload)
    assert any(check.name == "tpcdi_evidence" and check.message == problem for check in report.checks)


@pytest.mark.parametrize("name", sorted(BROKEN))
def test_every_gap_in_the_evidence_is_a_problem(name: str) -> None:
    breakage, expected = BROKEN[name]
    payload = complete_payload()
    breakage(payload)

    assert expected in corpus_rule.tpcdi_evidence_problems(payload)


@pytest.mark.parametrize("name", sorted(BROKEN))
def test_the_validator_refuses_every_broken_bundle_with_one_error_per_problem(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    open_tpcdi_status(monkeypatch)
    breakage, expected = BROKEN[name]
    payload = complete_payload()
    breakage(payload)

    (result,) = validate_bundles([_write(tmp_path, payload)])

    assert not result.ok
    assert expected in result.errors
    for problem in corpus_rule.tpcdi_evidence_problems(payload):
        assert problem in result.errors


@pytest.mark.parametrize("name", sorted(BROKEN))
def test_a_broken_result_never_reads_passed_and_is_not_admitted(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    open_tpcdi_status(monkeypatch)
    breakage, expected = BROKEN[name]
    payload = complete_payload()
    breakage(payload)
    if name == "old schema":
        payload["benchmark"]["tpcdi"] = copy.deepcopy(payload["benchmark"]["tpcdi"])

    try:
        result = _load(tmp_path, payload)
    except Exception as error:
        assert "requires schema version 2.10" in str(error)
        return

    assert result.validation_status == "NOT_VALIDATED"
    decision = publish_admission(result, "community")
    assert not decision.allowed
    assert decision.reason is not None


@pytest.mark.parametrize(
    ("name", "schedule", "ei1", "ei2"),
    [
        ("interval queries inside both updates", interval_schedule, 130.0, 95.0),
        ("an interval query after the second update", interval_after_update_schedule, 20.0, 20.0),
        ("a boundary query behind a long interval query", late_boundary_schedule, 70.0, 10.0),
        ("a retried query", retried_schedule, 11.0, 10.0),
    ],
)
def test_genuine_interval_and_retry_schedules_have_no_problems(
    name: str, schedule: Any, ei1: float, ei2: float
) -> None:
    payload = scheduled_payload(schedule, ei1, ei2)

    assert _block(payload)["validity"]["valid"] is True
    assert corpus_rule.tpcdi_evidence_problems(payload) == ()


def test_interval_poll_cannot_replace_the_boundary_poll() -> None:
    def schedule(start: float, end: float) -> list[Any]:
        return [execution for execution in interval_schedule(start, end) if execution.trigger != "boundary"]

    problems = corpus_rule.tpcdi_evidence_problems(scheduled_payload(schedule, 130.0, 95.0))
    assert "The visibility evidence has no successful boundary Visibility_2 query." in problems


def test_phase_start_cannot_follow_an_interval_poll() -> None:
    payload = scheduled_payload(interval_schedule, 130.0, 95.0)
    first, second, *_ = _visibility(payload)["executions"]
    first["kind"], second["kind"] = second["kind"], first["kind"]
    first["trigger"], second["trigger"] = second["trigger"], first["trigger"]
    problems = corpus_rule.tpcdi_evidence_problems(payload)
    assert "The first visibility query must be the phase-start Visibility_1 query." in problems


@pytest.mark.parametrize("scale", [0.01, 0.1, 1, 5])
def test_a_complete_subscale_bundle_has_no_problems(scale: float) -> None:
    assert corpus_rule.tpcdi_evidence_problems(complete_payload(scale)) == ()


@pytest.mark.parametrize(
    ("scale", "recorded"), [(0.01, "unofficial_subscale"), (1, "unofficial_subscale"), (3, None), (5, None)]
)
def test_a_bundle_records_the_subscale_compliance_class_only_below_the_smallest_standard_scale(
    scale: float, recorded: str | None
) -> None:
    payload = complete_payload(scale)

    assert payload["benchmark"].get("compliance_class") == recorded
    assert ("unofficial" in payload["summary"]["tpc_metrics"]) is (recorded is not None)


def test_a_complete_scale_three_bundle_is_accepted_only_with_an_open_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    close_tpcdi_status(monkeypatch)
    path = _write(tmp_path, complete_payload())

    (closed,) = validate_bundles([path])
    refused = publish_admission(load_result_file(path)[0], "community")

    assert closed.errors == ["TPC-DI bundles are not accepted while BenchBox reworks TPC-DI."]
    assert refused.allowed is False
    assert refused.reason == corpus_rule.TPCDI_CLOSED_REFUSAL

    open_tpcdi_status(monkeypatch)
    (opened,) = validate_bundles([path])
    result = load_result_file(path)[0]

    assert opened.ok, opened.errors
    assert result.validation_status.upper() == "PASSED"
    assert publish_admission(result, "community").allowed


def test_the_closed_data_keeps_tpcdi_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    close_tpcdi_status(monkeypatch)
    assert corpus_rule.load_data()["support_status"]["tpcdi"] == "document_only"
    assert corpus_rule.tpcdi_open() is False
    assert corpus_rule.tpcdi_open(open_rule_data()) is True


def test_scale_three_gets_the_own_lane_without_a_compliance_class() -> None:
    facts = corpus_rule.facts_from_result(complete_payload())
    data = open_rule_data()

    outcome = corpus_rule.derive_outcome(facts, data=data)

    assert (outcome.class_name, outcome.public_admission, outcome.maintainer_admission) == (
        corpus_rule.CLASS_NONE,
        True,
        True,
    )
    assert outcome.lanes == (corpus_rule.LANE_OWN,)
    assert outcome.labels == (corpus_rule.TPCDI_RESULT_LABEL,)
    assert corpus_rule.public_refusal_for_facts(facts, data) is None


def _native_edited_report_hash(payload: dict[str, Any]) -> None:
    _block(payload)["source"]["report_sha256"] = "0" * 64


def _native_edited_historical_rows(payload: dict[str, Any]) -> None:
    _block(payload)["row_counts"]["rh"] += 1


def _native_carrying_the_digen_report_hash(payload: dict[str, Any]) -> None:
    _block(payload)["source"]["report_sha256"] = corpus_rule.load_data()["tpcdi_source"]["references"]["digen"]["3.0"][
        "report_sha256"
    ]


def _native_mismatched_version(payload: dict[str, Any]) -> None:
    payload["benchmark"]["data_generator_backend_version"] = "9.9.9"


def _native_unverified_version(payload: dict[str, Any]) -> None:
    _native_mismatched_version(payload)
    _block(payload)["source"]["library_version"] = "9.9.9"


def _native_mismatched_backend(payload: dict[str, Any]) -> None:
    payload["benchmark"]["data_generator_backend"] = "legacy"


def _native_mismatched_digest(payload: dict[str, Any]) -> None:
    payload["benchmark"]["manifest_hash"] = "1" * 64


def _native_invalid_digest(payload: dict[str, Any]) -> None:
    for key in ("manifest_hash", "data_generation_hash"):
        payload["benchmark"][key] = "not-a-sha256"


NATIVE_BROKEN: dict[str, tuple[Callable[[dict[str, Any]], None], str]] = {
    "mismatched digest": (
        _native_mismatched_digest,
        "The staging manifest hash does not match the data generation hash.",
    ),
    "invalid digest": (_native_invalid_digest, "The native data generation hash is not a SHA-256 digest."),
    "mismatched version": (
        _native_mismatched_version,
        "The benchmark generator does not match the native TPC-DI source provider and version.",
    ),
    "unverified version": (
        _native_unverified_version,
        "The native TPC-DI library version has no verified source evidence.",
    ),
    "mismatched backend": (
        _native_mismatched_backend,
        "The benchmark generator does not match the native TPC-DI source provider and version.",
    ),
    "edited report hash": (
        _native_edited_report_hash,
        "The native report hash does not match the reference for scale factor 3.0.",
    ),
    "edited historical rows": (
        _native_edited_historical_rows,
        "The source row counts do not match the reference for scale factor 3.0.",
    ),
    "digen report hash": (
        _native_carrying_the_digen_report_hash,
        "The native report hash does not match the reference for scale factor 3.0.",
    ),
}


@pytest.mark.parametrize("scale", [3, 5, 10, 100])
def test_a_complete_native_bundle_has_no_problems(scale: int) -> None:
    payload = complete_payload(scale, native=True)

    assert _block(payload)["source"]["provider"] == "benchbox-datagen"
    assert corpus_rule.tpcdi_evidence_problems(payload) == ()
    outcome = corpus_rule.derive_outcome(corpus_rule.facts_from_result(payload), data=open_rule_data())
    assert outcome.public_admission
    assert outcome.lanes == (corpus_rule.LANE_OWN,)


@pytest.mark.parametrize(("measured", "claimed"), [(3, 10), (5, 10), (3, 100), (5, 100), (10, 100)])
def test_lower_scale_native_evidence_relabelled_upward_is_refused(measured: int, claimed: int) -> None:
    payload = complete_payload(measured, native=True)
    payload["benchmark"]["scale_factor"] = claimed

    problems = corpus_rule.tpcdi_evidence_problems(payload)
    assert f"The native report hash does not match the reference for scale factor {float(claimed)!r}." in problems
    assert f"The source row counts do not match the reference for scale factor {float(claimed)!r}." in problems
    assert (
        f"The native report hash is the reference for scale factor {float(measured)!r}, not this scale factor."
        in problems
    )
    outcome = corpus_rule.derive_outcome(corpus_rule.facts_from_result(payload), data=open_rule_data())
    assert outcome.public_admission is False


def test_native_audit_verdict_survives_result_reload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    open_tpcdi_status(monkeypatch)
    payload = complete_payload(native=True)

    assert payload["summary"]["validation"] == "passed"
    reloaded, _ = load_result_file(_write(tmp_path, payload))
    assert reloaded.validation_status == "passed"


def test_the_in_memory_result_view_carries_the_output_contract_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    open_tpcdi_status(monkeypatch)
    reloaded, _ = load_result_file(_write(tmp_path, complete_payload(native=True)))
    record = {"entries": {"corpus": {"digen/3/Batch1/Account.txt": "0" * 64}}, "output_evidence_class": "covered"}
    state = {**vars(reloaded), "data_generator_output_contract": record}
    assert tpcdi_bundle_view(state)["benchmark"]["data_generator_output_contract"] == record
    assert "data_generator_output_contract" not in tpcdi_bundle_view(vars(reloaded))["benchmark"]


def test_the_in_memory_result_view_checks_the_etl_platform_against_its_platform(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    open_tpcdi_status(monkeypatch)
    payload = complete_payload()
    _block(payload)["etl"]["platform"] = payload["platform"]["name"]
    reloaded, _ = load_result_file(_write(tmp_path, payload))
    assert corpus_rule.tpcdi_evidence_problems(tpcdi_bundle_view(vars(reloaded))) == ()

    vars(reloaded)["tpcdi"]["etl"]["platform"] = "otherengine"
    assert "The ETL provenance does not match the shipped TPC-DI profile." in corpus_rule.tpcdi_evidence_problems(
        tpcdi_bundle_view(vars(reloaded))
    )


def test_2_10_accepts_digen_but_not_the_native_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from jsonschema import Draft202012Validator

    open_tpcdi_status(monkeypatch)
    validator = Draft202012Validator(build_result_bundle_schema())
    historical = complete_payload()
    historical["result_schema_version"] = historical["version"] = "2.10"
    historical["benchmark"].pop("data_generator_backend", None)
    historical["benchmark"]["tpcdi"]["etl"].pop("platform", None)
    del _block(historical)["audit"]["executed_sql_sha256"]
    assert validator.is_valid(historical)
    reloaded, _ = load_result_file(_write(tmp_path, historical))
    assert reloaded.validation_status == "passed"
    assert facts_for_result(reloaded).tpcdi_problems == ()
    reexported = build_result_payload(reloaded)
    assert reexported["result_schema_version"] == "2.10"
    SchemaV2Validator().validate(reexported)

    native = complete_payload(native=True)
    assert validator.is_valid(native)
    native["result_schema_version"] = native["version"] = "2.10"
    assert not validator.is_valid(native)
    with pytest.raises(ResultLoadError, match="native TPC-DI source requires result schema version 2.11"):
        load_result_file(_write(tmp_path, native))


def test_legacy_digen_cannot_claim_a_native_backend() -> None:
    payload = complete_payload()
    payload["benchmark"]["data_generator_backend"] = "benchbox-datagen"
    payload["benchmark"]["data_generator_backend_version"] = "0.2.0"
    assert "The benchmark generator does not match the DIGen source provider." in corpus_rule.tpcdi_evidence_problems(
        payload
    )


STORED_DIGEN_REFERENCES = {
    3: ("bd6c3292471e5b16612add8117272c8cf160ef22009e2fa74d23f1bda2cabc5d", (4539962, 19900, 19855)),
    5: ("473a7b6ebf037b6fb4c790e5cb09a080b791220ae4533430ecb6354da6e528b8", (7804509, 33380, 33455)),
}


@pytest.mark.parametrize("scale", sorted(STORED_DIGEN_REFERENCES))
def test_a_stored_digen_result_with_the_reference_tools_and_report_keeps_its_outcome(
    scale: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    open_tpcdi_status(monkeypatch)
    report_sha256, counts = STORED_DIGEN_REFERENCES[scale]
    payload = complete_payload(scale)
    source = _block(payload)["source"]
    assert (
        source["provider"],
        source["digen_version"],
        source["pdgf_version"],
        source["tools_sha256"],
        source["report_sha256"],
    ) == (
        "digen",
        "1.1.0",
        "PDGF v2.5_#1343_b4177",
        "d9c10de5dafa781ddd4df72453f50af2f0c9c7ccfa0cbae99ed0be70a2ede22b",
        report_sha256,
    )
    assert tuple(_block(payload)["row_counts"].values()) == counts
    assert corpus_rule.tpcdi_evidence_problems(payload) == ()

    reloaded, _ = load_result_file(_write(tmp_path, payload))
    assert reloaded.validation_status == "passed"
    assert facts_for_result(reloaded).tpcdi_problems == ()


def test_the_historical_digen_rule_data_keeps_its_tools_and_references() -> None:
    data = corpus_rule.load_data()["tpcdi_source"]
    assert data["providers"] == ["digen", "benchbox-datagen", "benchbox-datagen-downsampled"]
    assert data["tools"] == {
        "provider": "digen",
        "digen_version": "1.1.0",
        "pdgf_version": "PDGF v2.5_#1343_b4177",
        "sha256": "d9c10de5dafa781ddd4df72453f50af2f0c9c7ccfa0cbae99ed0be70a2ede22b",
    }
    for scale, (report_sha256, counts) in STORED_DIGEN_REFERENCES.items():
        reference = data["references"]["digen"][f"{scale}.0"]
        assert reference["report_sha256"] == report_sha256
        assert tuple(reference["row_counts"].values()) == counts


@pytest.mark.parametrize("name", sorted(NATIVE_BROKEN))
def test_an_altered_native_result_is_refused_by_the_evidence_rule(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    open_tpcdi_status(monkeypatch)
    breakage, expected = NATIVE_BROKEN[name]
    payload = complete_payload(native=True)
    breakage(payload)

    assert expected in corpus_rule.tpcdi_evidence_problems(payload)
    (result,) = validate_bundles([_write(tmp_path, payload)])
    assert not result.ok
    assert expected in result.errors
    facts = corpus_rule.facts_from_result(payload)
    assert corpus_rule.derive_outcome(facts, data=open_rule_data()).public_admission is False


@pytest.mark.parametrize("scale", [3.0, 5.0, 10.0, 100.0])
def test_every_standard_scale_is_ranked(scale: float) -> None:
    facts = corpus_rule.facts_from_result(complete_payload(scale))

    outcome = corpus_rule.derive_outcome(facts, data=open_rule_data())

    assert outcome.public_admission and outcome.maintainer_admission
    assert outcome.lanes == (corpus_rule.LANE_OWN,)
    assert outcome.score_source == corpus_rule.SCORE_TPC_DI_RPS
    assert outcome.labels == (corpus_rule.TPCDI_RESULT_LABEL,)


def test_a_scale_close_to_three_is_admitted_without_a_ranking_lane() -> None:
    payload = complete_payload(4)
    payload["benchmark"]["scale_factor"] = 3.0000000005

    facts = corpus_rule.facts_from_result(payload)
    outcome = corpus_rule.derive_outcome(facts, data=open_rule_data())

    assert outcome.public_admission and outcome.maintainer_admission
    assert outcome.score_source == corpus_rule.SCORE_TIMINGS_ONLY
    assert outcome.labels == (corpus_rule.TPCDI_RESULT_LABEL, corpus_rule.NONSTANDARD_SCALE_LABEL)
    assert not outcome.ranked


@pytest.mark.parametrize("scale", [4, 7])
def test_a_nonstandard_scale_is_admitted_unranked_and_labelled_nonstandard(
    scale: float, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = complete_payload(scale)
    facts = corpus_rule.facts_from_result(payload)
    data = open_rule_data()

    outcome = corpus_rule.derive_outcome(facts, data=data)

    assert outcome.public_admission and outcome.maintainer_admission
    assert outcome.lanes == ()
    assert outcome.labels == (corpus_rule.TPCDI_RESULT_LABEL, corpus_rule.NONSTANDARD_SCALE_LABEL)
    assert not outcome.ranked

    open_tpcdi_status(monkeypatch)
    path = _write(tmp_path, payload)
    (validated,) = validate_bundles([path])
    assert validated.ok, validated.errors
    assert any("nonstandard-scale" in warning for warning in validated.warnings)
    assert publish_admission(load_result_file(path)[0], "community").allowed


@pytest.mark.parametrize("scale", [0.01, 0.1, 1.0])
def test_a_downsampled_scale_is_subscale_in_its_own_lane_with_the_subscale_label(scale: float) -> None:
    outcome = corpus_rule.derive_outcome(corpus_rule.facts_from_result(complete_payload(scale)), data=open_rule_data())

    assert outcome.class_name == corpus_rule.CLASS_SUBSCALE
    assert outcome.lanes == (corpus_rule.LANE_SUBSCALE,)
    assert outcome.labels == (corpus_rule.TPCDI_RESULT_LABEL, "Subscale")
    assert outcome.score_source == corpus_rule.SCORE_TPC_DI_RPS
    assert outcome.maintainer_admission and not outcome.public_admission
    assert outcome.ranked
    assert subscale_policy.effective_compliance_class("tpcdi", scale, None) == "unofficial_subscale"


def test_a_scale_between_the_standard_scales_is_nonstandard_never_subscale() -> None:
    payload = complete_payload(4)
    payload["benchmark"]["scale_factor"] = 3.5
    outcome = corpus_rule.derive_outcome(corpus_rule.facts_from_result(payload), data=open_rule_data())

    assert subscale_policy.effective_compliance_class("tpcdi", 3.5, None) == "unofficial_nonstandard"
    assert subscale_policy.effective_compliance_class("tpcdi", 2.0, None) == "unofficial_nonstandard"
    assert outcome.class_name != corpus_rule.CLASS_SUBSCALE
    assert outcome.lanes == ()
    assert outcome.labels == (corpus_rule.TPCDI_RESULT_LABEL, corpus_rule.NONSTANDARD_SCALE_LABEL)


def _downsample_field(name: str, value: Any) -> Callable[[dict[str, Any]], None]:
    def edit(payload: dict[str, Any]) -> None:
        _block(payload)["source"][name] = value

    return edit


DOWNSAMPLE_BROKEN: dict[str, tuple[Callable[[dict[str, Any]], None], str]] = {
    "other sampler version": (
        _downsample_field("downsampler_version", "0"),
        "The downsampler version is not one BenchBox accepts.",
    ),
    "no seed": (_downsample_field("seed", None), "The downsampling seed is missing."),
    "other target scale": (
        _downsample_field("target_scale", 0.1),
        "The downsampled target scale does not match the benchmark scale factor.",
    ),
    "other source scale": (
        _downsample_field("source_scale_factor", 5),
        "The downsampled source is not the verified source scale factor.",
    ),
    "unverified source version": (
        _downsample_field("source_library_version", "9.9.9"),
        "The native TPC-DI library version has no verified source evidence.",
    ),
    "unknown source data": (
        _downsample_field("source_data_sha256", "0" * 64),
        "The source staging data is not the verified native source for its scale factor.",
    ),
    "other manifest hash": (
        _downsample_field("manifest_hash", "1" * 64),
        "The downsampled manifest hash does not match the data generation hash.",
    ),
}


@pytest.mark.parametrize("name", sorted(DOWNSAMPLE_BROKEN))
def test_an_altered_downsample_record_is_refused_by_the_evidence_rule(name: str) -> None:
    breakage, expected = DOWNSAMPLE_BROKEN[name]
    payload = complete_payload(0.01)
    breakage(payload)

    assert expected in corpus_rule.tpcdi_evidence_problems(payload)


def test_a_full_generator_source_cannot_claim_a_test_scale() -> None:
    payload = complete_payload(0.01)
    _block(payload)["source"] = complete_payload(3)["benchmark"]["tpcdi"]["source"]

    assert corpus_rule.tpcdi_evidence_problems(payload) == ("A test scale factor needs a downsampled source.",)


@pytest.mark.parametrize("scale", [0.5, 2])
def test_a_downsampled_source_is_refused_at_a_scale_that_is_not_a_test_scale(scale: float) -> None:
    payload = complete_payload(0.01)
    payload["benchmark"]["scale_factor"] = scale
    _block(payload)["source"]["target_scale"] = scale

    assert "A downsampled source supplies only the test scales 0.01, 0.1, 1." in (
        corpus_rule.tpcdi_evidence_problems(payload)
    )


def test_the_downsample_test_scales_are_registered_as_test_scales_and_not_as_standard_scales() -> None:
    data = corpus_rule.load_data()
    reference = data["tpcdi_source"]["downsample"]
    scales = data["scales"]["tpcdi"]

    assert reference["target_scales"] == scales["test"] == [0.01, 0.1, 1.0]
    assert not set(scales["test"]) & set(scales["standard"])
    assert all(
        subscale_policy.effective_compliance_class("tpcdi", scale, None) == "unofficial_subscale"
        for scale in reference["target_scales"]
    )


def test_the_pinned_references_are_keyed_by_sampler_version_and_never_by_library_version() -> None:
    reference = corpus_rule.load_data()["tpcdi_source"]["downsample"]

    assert sorted(reference["references"]) == reference["downsampler_versions"]


PINNED_SEED_PROBLEM = "The downsampling seed is not the pinned seed."
PINNED_HASH_PROBLEM = "The downsampled manifest hash is not the pinned reference for this scale factor."
PINNED_COUNTS_PROBLEM = "The downsampled row counts are not the pinned reference for this scale factor."


@pytest.mark.parametrize("scale", [0.01, 0.1, 1])
def test_the_pinned_downsample_references_are_accepted(scale: float) -> None:
    payload = complete_payload(scale)
    sampler = _block(payload)["source"]["downsampler_version"]
    pinned = corpus_rule.load_data()["tpcdi_source"]["downsample"]["references"][sampler][repr(float(scale))]

    assert _block(payload)["source"]["manifest_hash"] == pinned["manifest_hash"]
    assert _block(payload)["row_counts"] == pinned["row_counts"]
    assert corpus_rule.tpcdi_evidence_problems(payload) == ()


def test_a_downsample_with_another_seed_is_refused() -> None:
    payload = complete_payload(0.01)
    _block(payload)["source"]["seed"] = 7

    assert PINNED_SEED_PROBLEM in corpus_rule.tpcdi_evidence_problems(payload)


def test_a_downsample_with_another_manifest_hash_is_refused() -> None:
    payload = complete_payload(0.1)
    _block(payload)["source"]["manifest_hash"] = "1" * 64
    payload["benchmark"]["data_generation_hash"] = payload["benchmark"]["manifest_hash"] = "1" * 64

    assert PINNED_HASH_PROBLEM in corpus_rule.tpcdi_evidence_problems(payload)


def test_a_downsample_with_other_row_counts_is_refused() -> None:
    payload = complete_payload(1)
    _block(payload)["row_counts"]["rh"] += 1

    assert PINNED_COUNTS_PROBLEM in corpus_rule.tpcdi_evidence_problems(payload)


def test_a_list_valued_source_library_version_is_a_problem_not_an_error() -> None:
    payload = complete_payload(0.01)
    _block(payload)["source"]["source_library_version"] = ["0.3.0"]

    assert "The native TPC-DI library version has no verified source evidence." in (
        corpus_rule.tpcdi_evidence_problems(payload)
    )


def test_the_downsample_schema_requires_its_provenance_fields() -> None:
    from jsonschema import Draft202012Validator

    validator = Draft202012Validator(build_result_bundle_schema())
    payload = complete_payload(0.01)
    assert validator.is_valid(payload)
    del _block(payload)["source"]["source_data_sha256"]
    assert not validator.is_valid(payload)


def test_closed_data_refuses_every_outcome_even_for_a_complete_bundle(monkeypatch: pytest.MonkeyPatch) -> None:
    close_tpcdi_status(monkeypatch)
    facts = corpus_rule.facts_from_result(complete_payload())

    outcome = corpus_rule.derive_outcome(facts)

    assert not outcome.public_admission and not outcome.maintainer_admission
    assert outcome.lanes == ()
    assert corpus_rule.public_refusal_for_facts(facts) == corpus_rule.TPCDI_CLOSED_REFUSAL


def test_facts_carry_the_problems_through_the_stored_json() -> None:
    payload = complete_payload()
    _changed_staging(payload)
    facts = corpus_rule.facts_from_result(payload)
    restored = facts_from_json(facts_to_json(facts))
    changed = "The DIGen staging files were not shown unchanged after loading."

    assert facts.tpcdi_problems == (changed,)
    assert restored is not None and restored.tpcdi_problems == facts.tpcdi_problems
    assert corpus_rule.public_refusal_for_facts(restored) == changed


def test_an_old_stored_row_without_the_problems_reads_as_block_missing() -> None:
    old = json.loads(facts_to_json(corpus_rule.facts_from_result(complete_payload())))
    del old["tpcdi_problems_v2"]

    restored = facts_from_json(json.dumps(old))

    assert restored is not None
    assert restored.tpcdi_problems == (corpus_rule.TPCDI_RESULT_BLOCK_MISSING,)
    other = dict(old, benchmark="tpch")
    assert facts_from_json(json.dumps(other)).tpcdi_problems is None


def test_the_legacy_withdrawn_check_stays_ahead_of_the_evidence_rule() -> None:
    from tests.fixtures.result_dict_fixtures import make_benchmark_results

    result = make_benchmark_results(benchmark_id="tpcdi", benchmark_name="TPC-DI", validation_status="PASSED")
    result.execution_metadata = {**(result.execution_metadata or {}), "legacy_result_note": "legacy"}

    assert publish_admission(result, "community").code == "legacy_tpcdi"


def test_the_database_stores_a_tpcdi_row_never_ranks_it_and_never_trusts_a_stale_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    open_tpcdi_status(monkeypatch)
    path = _write(tmp_path, complete_payload())
    result, payload = load_result_file(path)
    database = ResultDatabase(tmp_path / "results.db")

    database.store_result(result, data=payload)
    stored = database.get_result(result.execution_id)

    assert stored is not None
    assert stored.validation_status == "PASSED"
    assert stored.outcome.public_admission
    for include_unofficial in (False, True):
        assert database.calculate_rankings("tpcdi", 3.0, include_unofficial=include_unofficial) == []
        assert database.calculate_rankings("TPC-DI", 3, include_unofficial=include_unofficial) == []

    close_tpcdi_status(monkeypatch)
    reopened = database.get_result(result.execution_id)

    assert reopened is not None
    assert reopened.validation_status == "NOT_VALIDATED"
    assert database.count_results(benchmark="TPC-DI") == 1


def test_a_stored_row_without_problems_reads_not_validated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    open_tpcdi_status(monkeypatch)
    result, payload = load_result_file(_write(tmp_path, complete_payload()))
    database = ResultDatabase(tmp_path / "results.db")
    database.store_result(result, data=payload)
    old = json.loads(facts_to_json(corpus_rule.facts_from_result(payload)))
    old["tpcdi_problems"] = old.pop("tpcdi_problems_v2")
    with database._connection() as connection:
        connection.execute("UPDATE results SET facts_json = ?", (json.dumps(old),))
        connection.commit()

    stored = database.get_result(result.execution_id)

    assert stored is not None
    assert stored.validation_status == "NOT_VALIDATED"


@pytest.mark.parametrize("spelling", ["tpcdi", "TPC-DI", "tpc_di", " TPCDI "])
def test_the_rankings_command_says_why_nothing_is_ranked(spelling: str, tmp_path: Path) -> None:
    runner = CliRunner()

    output = runner.invoke(
        cli, ["report", "rankings", "-b", spelling, "-s", "3", "--db-path", str(tmp_path / "results.db")]
    ).output

    flat = " ".join(output.split())
    assert "never ranked in the local results database" in flat
    assert "TPC_DI_RPS" in flat
    assert "https://benchbox.dev/results/" in flat


@pytest.mark.parametrize("ranked", ["TPC-H", "TPC-DS"])
def test_the_rankings_command_names_stored_tpcdi_rows_whatever_benchmark_it_ranks(
    ranked: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    open_tpcdi_status(monkeypatch)
    result, payload = load_result_file(_write(tmp_path, complete_payload()))
    db_path = tmp_path / "results.db"
    ResultDatabase(db_path).store_result(result, data=payload)

    output = CliRunner().invoke(cli, ["report", "rankings", "-b", ranked, "-s", "1", "--db-path", str(db_path)]).output

    flat = " ".join(output.split())
    assert "never ranked in the local results database" in flat
    assert "https://benchbox.dev/results/" in flat


@pytest.mark.parametrize("scale", [0.01, 0.1, 1.0])
def test_a_test_scale_is_still_subscale_and_not_nonstandard_when_the_rule_data_is_unreadable(
    scale: float, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unreadable(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("the corpus rule data cannot be read")

    monkeypatch.setattr(subscale_policy._corpus_rule, "load_data", unreadable)

    assert subscale_policy.effective_compliance_class("tpcdi", scale, None) == "unofficial_subscale"
    assert not subscale_policy.is_nonstandard_scale("tpcdi", scale)
    assert subscale_policy.is_nonstandard_scale("tpcdi", 2.0)


def test_every_standard_tpcdi_scale_has_registry_cases_for_staging_and_bundles() -> None:
    from benchbox.core.tpcdi.compliance import TPCDI_STANDARD_SCALES
    from benchbox.utils import datagen_contract_registry as registry

    for scale in TPCDI_STANDARD_SCALES:
        assert registry.current_entries("tpcdi", registry.PURPOSE_FRESHNESS, scale)
        assert registry.current_entries("tpcdi", registry.PURPOSE_CORPUS, scale)


def test_a_display_name_ending_in_sql_matches_the_etl_platform() -> None:
    payload = complete_payload()
    payload["platform"]["name"] = "PySpark SQL"
    _block(payload)["etl"] = _etl_evidence(profile_for("pyspark"))

    assert "The ETL provenance does not match the shipped TPC-DI profile." not in corpus_rule.tpcdi_evidence_problems(
        payload
    )
