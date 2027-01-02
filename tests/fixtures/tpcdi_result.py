from __future__ import annotations

import copy
import hashlib
import sys
import tempfile
from collections.abc import Callable
from datetime import datetime, timedelta
from functools import cache
from pathlib import Path
from typing import Any
from unittest import mock

from pytest import MonkeyPatch

from benchbox.core.results import corpus_rule, subscale_policy
from benchbox.core.results.models import SetupPhase, ValidationPhase
from benchbox.core.results.schema import build_result_payload
from benchbox.core.tpcdi import benchmark as benchmark_module, phases, result_block
from benchbox.core.tpcdi.appendix import load_appendix_sql, stored_sha256
from benchbox.core.tpcdi.audit import FINAL_BATCH, AuditOutcome, AuditResult, audit_inventory
from benchbox.core.tpcdi.benchmark import TPCDIBenchmark
from benchbox.core.tpcdi.hooks import TPCDIRuntime
from benchbox.core.tpcdi.phases import PhaseRecord
from benchbox.core.tpcdi.platform_power import timed_row
from benchbox.core.tpcdi.platform_profile import profile_for
from benchbox.core.tpcdi.reference_counts import (
    DOWNSAMPLE_REFERENCES,
    NATIVE_SOURCE_DATA_SHA256,
    REFERENCE_SOURCES,
)
from benchbox.core.tpcdi.sources import downsample
from benchbox.core.tpcdi.validity import evaluate_validity
from benchbox.core.tpcdi.visibility import VisibilityExecution, evaluate_visibility
from benchbox.platforms.duckdb_tpcdi import DuckDBTPCDIHooks
from benchbox.validation import bundle


def duckdb_runtime() -> TPCDIRuntime:
    profile = profile_for("duckdb", "sql")
    assert profile is not None
    return TPCDIRuntime(profile, DuckDBTPCDIHooks(None))


def _source_reference(scale_factor: float, provider: str = "digen") -> tuple[str, dict[str, int]]:
    reference = REFERENCE_SOURCES[provider].get(int(scale_factor)) if float(scale_factor).is_integer() else None
    if reference is not None:
        return reference["report_sha256"], dict(reference["row_counts"])
    report = hashlib.sha256(f"report {float(scale_factor)!r}".encode()).hexdigest()
    base = round(scale_factor * 1000)
    return report, {"rh": base * 1000 + 11, "ri1": base + 7, "ri2": base + 5}


def native_manifest(scale_factor: float = 3) -> dict[str, Any]:
    report, counts = _source_reference(scale_factor, "benchbox-datagen")
    return {
        "scale_factor": scale_factor,
        "manifest_hash": "b" * 64,
        "source": {
            "provider": "benchbox-datagen",
            "data_generation_version": 1,
            "library_version": "0.3.0",
            "row_counts": {"historical": counts["rh"], "incremental_1": counts["ri1"], "incremental_2": counts["ri2"]},
        },
        "tables": {"digen_report": {"formats": {"txt": [{"checksum": report}]}}},
    }


def downsampled_manifest(scale_factor: float) -> dict[str, Any]:
    _, counts = _source_reference(scale_factor, "benchbox-datagen")
    pinned = DOWNSAMPLE_REFERENCES[downsample.DOWNSAMPLER_VERSION].get(float(scale_factor))
    if pinned is not None:
        counts = pinned["row_counts"]
    return {
        "scale_factor": scale_factor,
        "manifest_hash": pinned["manifest_hash"] if pinned is not None else "c" * 64,
        "source": {
            "provider": "benchbox-datagen-downsampled",
            "data_generation_version": 1,
            "downsampler_version": downsample.DOWNSAMPLER_VERSION,
            "seed": downsample.DEFAULT_SEED,
            "target_scale": scale_factor,
            "source_scale_factor": downsample.SOURCE_SCALE,
            "source_data_sha256": NATIVE_SOURCE_DATA_SHA256[downsample.SOURCE_SCALE],
            "source_provider": "benchbox-datagen",
            "source_library_version": "0.3.0",
            "row_counts": {"historical": counts["rh"], "incremental_1": counts["ri1"], "incremental_2": counts["ri2"]},
        },
        "tables": {},
    }


def digen_manifest(scale_factor: float = 3) -> dict[str, Any]:
    report, counts = _source_reference(scale_factor)
    return {
        "scale_factor": scale_factor,
        "manifest_hash": "a" * 64,
        "source": {
            "provider": "digen",
            "data_generation_version": 1,
            "digen_version": "1.1.0",
            "pdgf_version": "PDGF v2.5_#1343_b4177",
            "tools_sha256": "d9c10de5dafa781ddd4df72453f50af2f0c9c7ccfa0cbae99ed0be70a2ede22b",
            "java_major": 8,
            "licence_notice_shown": True,
            "licence_notice": "Read /Users/example/tools/licence.txt before using DIGen.",
            "row_counts": {"historical": counts["rh"], "incremental_1": counts["ri1"], "incremental_2": counts["ri2"]},
        },
        "tables": {"digen_report": {"formats": {"txt": [{"checksum": report}]}}},
    }


_live_source_evidence = result_block._source_evidence
_live_source_generator = benchmark_module.source_generator


def _stored_digen_source_evidence(manifest: Any, staging_unchanged: bool) -> dict[str, Any]:
    source = manifest["source"]
    if source["provider"] != "digen":
        return _live_source_evidence(manifest, staging_unchanged)
    (report,) = manifest["tables"]["digen_report"]["formats"]["txt"]
    return {
        "provider": source["provider"],
        "digen_version": source["digen_version"],
        "pdgf_version": source["pdgf_version"],
        "tools_sha256": source["tools_sha256"],
        "report_sha256": report["checksum"],
        "java_major": source["java_major"],
        "licence_notice_shown": source["licence_notice_shown"],
        "staging_unchanged": staging_unchanged,
    }


def _stored_digen_source_generator(source: Any) -> tuple[str, str | None]:
    if source.get("provider") == "digen":
        return "legacy", None
    return _live_source_generator(source)


EXPERIMENTAL_STATUS = "experimental"
CLOSED_STATUS = "document_only"
TIMED_ROWS = ("TDI_HISTORICAL", "TDI_INCREMENTAL_1", "TDI_INCREMENTAL_2")


def rule_data_with_status(status: str) -> dict[str, Any]:
    data = dict(corpus_rule.load_data())
    data["support_status"] = {**data["support_status"], "tpcdi": status}
    return data


def open_rule_data() -> dict[str, Any]:
    return rule_data_with_status(EXPERIMENTAL_STATUS)


def _corpus_rule_copies() -> list[Any]:
    source = Path(corpus_rule.__file__).resolve()
    found = {id(module): module for module in (corpus_rule, bundle._corpus_rule, subscale_policy._corpus_rule)}
    for module in list(sys.modules.values()):
        namespace = vars(module) if module is not None else {}
        for candidate in (module, namespace.get("_corpus_rule")):
            if candidate is None or id(candidate) in found or "load_data" not in vars(candidate):
                continue
            path = vars(candidate).get("__file__")
            if path and Path(path).resolve() == source:
                found[id(candidate)] = candidate
    return list(found.values())


def pin_tpcdi_status(monkeypatch: Any, status: str) -> dict[str, Any]:
    data = rule_data_with_status(status)
    for module in _corpus_rule_copies():
        monkeypatch.setattr(module, "load_data", lambda *_args, **_kwargs: data)
    return data


def open_tpcdi_status(monkeypatch: Any) -> dict[str, Any]:
    return pin_tpcdi_status(monkeypatch, EXPERIMENTAL_STATUS)


def close_tpcdi_status(monkeypatch: Any) -> dict[str, Any]:
    return pin_tpcdi_status(monkeypatch, CLOSED_STATUS)


def _record(name: str, batch: int, second: int) -> PhaseRecord:
    return PhaseRecord(name, batch, datetime(2026, 11, 25, 12, 0, 0) + timedelta(seconds=second), float(second))


Schedule = Callable[[float, float], list[VisibilityExecution]]


def visibility_execution(
    kind: str, trigger: str, start: float, duration: float = 0.1, retried: bool = False
) -> VisibilityExecution:
    return VisibilityExecution(kind, trigger, start, start + duration, datetime(2026, 11, 25), None, retried)


def default_schedule(iu1_start: float, iu2_end: float) -> list[VisibilityExecution]:
    return [
        visibility_execution("Visibility_1", "phase_start", iu1_start + 0.5),
        visibility_execution("Visibility_2", "boundary", iu1_start + 11.0),
        visibility_execution("Visibility_1", "audit", iu2_end + 1),
    ]


def interval_schedule(iu1_start: float, iu2_end: float) -> list[VisibilityExecution]:
    return [
        visibility_execution("Visibility_1", "phase_start", iu1_start + 0.5),
        visibility_execution("Visibility_2", "interval", iu1_start + 60.5),
        visibility_execution("Visibility_2", "interval", iu1_start + 120.5),
        visibility_execution("Visibility_2", "boundary", iu1_start + 130.2),
        visibility_execution("Visibility_2", "interval", iu1_start + 190.2),
        visibility_execution("Visibility_1", "audit", iu2_end + 1),
    ]


def interval_after_update_schedule(iu1_start: float, iu2_end: float) -> list[VisibilityExecution]:
    return [
        visibility_execution("Visibility_1", "phase_start", iu1_start + 0.5),
        visibility_execution("Visibility_2", "boundary", iu1_start + 20.5),
        visibility_execution("Visibility_2", "interval", iu2_end + 40.5),
        visibility_execution("Visibility_1", "audit", iu2_end + 41.5),
    ]


def late_boundary_schedule(iu1_start: float, iu2_end: float) -> list[VisibilityExecution]:
    return [
        visibility_execution("Visibility_1", "phase_start", iu1_start + 0.5),
        visibility_execution("Visibility_2", "interval", iu1_start + 60.5, duration=30.0),
        visibility_execution("Visibility_2", "boundary", iu1_start + 90.5),
        visibility_execution("Visibility_1", "audit", iu1_start + 92.5),
    ]


def retried_schedule(iu1_start: float, iu2_end: float) -> list[VisibilityExecution]:
    first, boundary, audit = default_schedule(iu1_start, iu2_end)
    return [first, visibility_execution("Visibility_2", "boundary", iu1_start + 11.0, retried=True), audit]


def _visibility(iu1_start: float, iu2_end: float, schedule: Schedule) -> Any:
    return evaluate_visibility(schedule(iu1_start, iu2_end), iu1_start=iu1_start, iu2_end=iu2_end)


@cache
def _audit_pre_steps() -> tuple[dict[str, Any], ...]:
    return tuple(
        {"token": step.token, "replacement": step.replacement, "occurrences": step.occurrences}
        for step in load_appendix_sql("audit").pre_steps
    )


def build_complete_payload(
    scale_factor: float = 3,
    *,
    eh: float = 8.0,
    ei1: float = 11.0,
    ei2: float = 10.0,
    schedule: Schedule = default_schedule,
    native: bool = False,
) -> dict[str, Any]:
    class Target:
        def get_target_dialect(self) -> str:
            return "duckdb"

        def record_queried_files(self, tables: Any) -> None:
            pass

        def tpcdi_hooks(self) -> Any:
            return DuckDBTPCDIHooks(self)

    manifest = (
        downsampled_manifest(scale_factor)
        if scale_factor < downsample.SOURCE_SCALE
        else native_manifest(scale_factor)
        if native
        else digen_manifest(scale_factor)
    )
    initialization = _record(phases.INITIALIZATION_PHASE, 0, 1)
    measured = (
        _record(phases.HISTORICAL_PHASE, 1, 1 + eh),
        _record("iu1", 2, 1 + eh + ei1),
        _record("iu2", 3, 1 + eh + ei1 + ei2),
    )
    outcome = AuditOutcome(
        results=tuple(
            AuditResult(test, batch, "OK", "", True) for test, batches in audit_inventory().items() for batch in batches
        ),
        corrections=(),
        dvalues_not_stored=(),
        appendix_sha256=stored_sha256("audit"),
        executed_sql_sha256=corpus_rule.load_data()["tpcdi_audit"]["accepted_audit_receipts"]["duckdb:sql"][-1][
            "sql_sha256"
        ],
        pre_steps=_audit_pre_steps(),
        latest_batch=FINAL_BATCH,
    )
    validity = evaluate_validity(
        (initialization, *measured), _visibility(measured[0].completed_mono, measured[2].completed_mono, schedule)
    )
    with (
        mock.patch.object(phases, "verify_staging", lambda _path: manifest),
        mock.patch.object(result_block, "_source_evidence", _stored_digen_source_evidence),
        mock.patch.object(benchmark_module, "source_generator", _stored_digen_source_generator),
        mock.patch.object(benchmark_module, "run_initialization", lambda *_args, **_kwargs: initialization),
        tempfile.TemporaryDirectory() as output,
    ):
        benchmark = TPCDIBenchmark(scale_factor=scale_factor, output_dir=Path(output))
        benchmark.run_skipped_data_load(Target(), None)
        benchmark.record_power_phases(initialization, measured, outcome, validity, staging_unchanged=True)
        rows = [
            timed_row(name, previous, current, position, {})
            for position, (name, previous, current) in enumerate(
                zip(TIMED_ROWS, (initialization, *measured), measured), start=1
            )
        ]
        result = benchmark.create_enhanced_benchmark_result(
            "DuckDB",
            rows,
            test_execution_type="power",
        )
        result.execution_phases.setup = SetupPhase(validation=ValidationPhase(0, "PASSED", "PASSED", "PASSED"))
        return build_result_payload(result)


_COMPLETE: dict[str, dict[str, Any]] = {}


def complete_payload(scale_factor: float = 3, *, native: bool = False) -> dict[str, Any]:
    key = f"{scale_factor!r}:{native}"
    if key not in _COMPLETE:
        with MonkeyPatch.context() as producer:
            open_tpcdi_status(producer)
            _COMPLETE[key] = build_complete_payload(scale_factor, native=native)
    return copy.deepcopy(_COMPLETE[key])


def scheduled_payload(schedule: Schedule, ei1: float, ei2: float, scale_factor: float = 3) -> dict[str, Any]:
    return build_complete_payload(scale_factor, ei1=ei1, ei2=ei2, schedule=schedule)


def as_engine(payload: dict[str, Any], name: str, mode: str) -> dict[str, Any]:
    rule = corpus_rule.load_data()
    payload["platform"]["name"] = name
    block = payload["benchmark"]["tpcdi"]
    etl, audit, key = block["etl"], block["audit"], f"{name.lower()}:{mode}"
    etl["platform"] = name.lower()
    etl["strategies"] = dict(rule["tpcdi_etl"]["accepted_strategies"][key][-1])
    etl["sql_sha256"] = rule["tpcdi_etl"]["accepted_sql_sha256"][key][-1]
    audit["approved_modifications"] = list(rule["tpcdi_audit"]["approved_modifications"][key])
    audit["executed_sql_sha256"] = rule["tpcdi_audit"]["accepted_audit_receipts"][key][-1]["sql_sha256"]
    return payload


def as_polars_dataframe(payload: dict[str, Any]) -> dict[str, Any]:
    for section in ("execution", "config"):
        payload.setdefault(section, {})["mode"] = "dataframe"
    payload["platform"]["config"]["execution_mode"] = "dataframe"
    payload["benchmark"]["tpcdi"]["audit"]["engine"] = "duckdb-export"
    return as_engine(payload, "Polars", "dataframe")
