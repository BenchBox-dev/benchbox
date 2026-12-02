from __future__ import annotations

import copy
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest import mock

from benchbox.core.results import corpus_rule, subscale_policy
from benchbox.core.results.schema import build_result_payload
from benchbox.core.tpcdi import benchmark as benchmark_module, phases
from benchbox.core.tpcdi.audit import AuditOutcome, AuditResult
from benchbox.core.tpcdi.benchmark import TPCDIBenchmark
from benchbox.core.tpcdi.phases import PhaseRecord
from benchbox.core.tpcdi.platform_power import timed_row
from benchbox.core.tpcdi.validity import evaluate_validity
from benchbox.core.tpcdi.visibility import VisibilityExecution, evaluate_visibility
from benchbox.validation import bundle


def digen_manifest(scale_factor: float = 3) -> dict[str, Any]:
    return {
        "scale_factor": scale_factor,
        "manifest_hash": "a" * 64,
        "source": {
            "provider": "digen",
            "data_generation_version": 1,
            "digen_version": "1.1.0",
            "pdgf_version": "2.5",
            "tools_sha256": "b" * 64,
            "java_major": 8,
            "licence_notice_shown": True,
            "licence_notice": "Read /Users/example/tools/licence.txt before using DIGen.",
            "row_counts": {"historical": 4_539_962, "incremental_1": 19_900, "incremental_2": 19_855},
        },
        "tables": {"digen_report": {"formats": {"txt": [{"checksum": "c" * 64}]}}},
    }


EXPERIMENTAL_STATUS = "experimental"
CLOSED_STATUS = "document_only"
TIMED_ROWS = ("TDI_HISTORICAL", "TDI_INCREMENTAL_1", "TDI_INCREMENTAL_2")


def rule_data_with_status(status: str) -> dict[str, Any]:
    data = dict(corpus_rule.load_data())
    data["support_status"] = {**data["support_status"], "tpcdi": status}
    return data


def open_rule_data() -> dict[str, Any]:
    return rule_data_with_status(EXPERIMENTAL_STATUS)


def pin_tpcdi_status(monkeypatch: Any, status: str) -> dict[str, Any]:
    data = rule_data_with_status(status)
    for module in (corpus_rule, bundle._corpus_rule, subscale_policy._corpus_rule):
        monkeypatch.setattr(module, "load_data", lambda *_args, **_kwargs: data)
    return data


def open_tpcdi_status(monkeypatch: Any) -> dict[str, Any]:
    return pin_tpcdi_status(monkeypatch, EXPERIMENTAL_STATUS)


def close_tpcdi_status(monkeypatch: Any) -> dict[str, Any]:
    return pin_tpcdi_status(monkeypatch, CLOSED_STATUS)


def _record(name: str, batch: int, second: int) -> PhaseRecord:
    return PhaseRecord(name, batch, datetime(2026, 11, 25, 12, 0, second), float(second))


def _visibility(iu1_start: float, iu2_end: float) -> Any:
    def execution(kind: str, trigger: str, start: float) -> VisibilityExecution:
        return VisibilityExecution(kind, trigger, start, start + 0.1, datetime(2026, 11, 25))

    return evaluate_visibility(
        [
            execution("Visibility_1", "phase_start", iu1_start + 0.5),
            execution("Visibility_2", "boundary", 20.0),
            execution("Visibility_1", "audit", iu2_end + 1),
        ],
        iu1_start=iu1_start,
        iu2_end=iu2_end,
    )


def build_complete_payload(scale_factor: float = 3) -> dict[str, Any]:
    class Target:
        allow_third_party_extensions = False

        def get_target_dialect(self) -> str:
            return "duckdb"

    manifest = digen_manifest(scale_factor)
    initialization = _record(phases.INITIALIZATION_PHASE, 0, 1)
    measured = (_record(phases.HISTORICAL_PHASE, 1, 9), _record("iu1", 2, 20), _record("iu2", 3, 30))
    outcome = AuditOutcome(
        results=(AuditResult("DimTrade row count", 1, "OK", "", True),),
        corrections=(),
        dvalues_not_stored=(),
        appendix_sha256="0" * 64,
        pre_steps=(),
        latest_batch=1,
    )
    validity = evaluate_validity((initialization, *measured), _visibility(measured[0].completed_mono, 30.0))
    with (
        mock.patch.object(phases, "verify_staging", lambda _path: manifest),
        mock.patch.object(benchmark_module, "prepare_xml_reader", lambda *_args, **_kwargs: None),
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
        result = benchmark.create_enhanced_benchmark_result("DuckDB", rows, test_execution_type="power")
        payload = build_result_payload(result)
    payload["summary"]["validation"] = "passed"
    payload["phases"]["validation"] = {"status": "PASSED"}
    return payload


_COMPLETE: dict[str, dict[str, Any]] = {}


def complete_payload(scale_factor: float = 3) -> dict[str, Any]:
    key = repr(scale_factor)
    if key not in _COMPLETE:
        _COMPLETE[key] = build_complete_payload(scale_factor)
    return copy.deepcopy(_COMPLETE[key])
