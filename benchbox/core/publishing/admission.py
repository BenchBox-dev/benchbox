# Copyright 2026 Joe Harris / BenchBox Project
# Licensed under the MIT License.

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from benchbox.core.results.corpus_rule import public_refusal_for_facts
from benchbox.core.results.result_outcome import facts_for_result
from benchbox.core.results.status import result_non_clean_reason
from benchbox.core.results.submit_classification import PUBLIC_REFUSAL_REASONS
from benchbox.core.results.subscale_policy import normalize_tpc_benchmark_id
from benchbox.core.results.tpcdi_audit import LEGACY_TPCDI_REFUSAL, legacy_tpcdi_note


@dataclass(frozen=True)
class PublishAdmissionDecision:
    allowed: bool
    reason: str | None = None
    code: str | None = None


def publish_admission(result: Any, label: str) -> PublishAdmissionDecision:
    if legacy_tpcdi_note(result) is not None:
        return PublishAdmissionDecision(allowed=False, code="legacy_tpcdi", reason=LEGACY_TPCDI_REFUSAL)
    facts = facts_for_result(result)
    refusal = public_refusal_for_facts(facts)
    if refusal is not None:
        reason = PUBLIC_REFUSAL_REASONS.get(refusal, refusal)
        if reason in {"unofficial_nonstandard", "unofficial_subscale"}:
            if facts.benchmark == "tpcdi":
                return PublishAdmissionDecision(allowed=False, code="non_clean", reason=refusal)
            if label.lower() == "unofficial-research":
                return PublishAdmissionDecision(allowed=True)
            return PublishAdmissionDecision(allowed=False, code="unofficial_compliance", reason=reason)
        if reason == "validation_failed":
            reason = result_non_clean_reason(result) or reason
        return PublishAdmissionDecision(allowed=False, code="non_clean", reason=reason)
    return PublishAdmissionDecision(allowed=True)


TPC_BENCHMARK_DISPLAY_NAMES = {"tpch": "TPC-H", "tpcds": "TPC-DS", "tpcdi": "TPC-DI"}


def unofficial_result_subject(result: Any) -> str:
    display_name = TPC_BENCHMARK_DISPLAY_NAMES.get(normalize_tpc_benchmark_id(getattr(result, "benchmark_name", None)))
    return f"an unofficial {display_name or 'TPC'} configuration"


def is_tpcds_result(result: Any) -> bool:
    return normalize_tpc_benchmark_id(getattr(result, "benchmark_name", None)) == "tpcds"
