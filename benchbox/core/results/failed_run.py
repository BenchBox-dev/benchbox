from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from benchbox.core.results.canonical_json import canonical_json_text
from benchbox.core.results.exporter import _redact_usernames
from benchbox.core.results.schema import build_plans_payload, build_result_payload
from benchbox.core.results.status import validation_failure_summary
from benchbox.validation.bundle import FAILED_RUN_SUFFIX

FAILED_RUN_DIRNAME = "failed"
FAILED_RUN_ARTIFACT_TYPE = "benchbox.failed_run"
FAILED_RUN_ARTIFACT_VERSION = 1


def failed_run_artifact_path(results_dir: Path, filename_base: str) -> Path:
    return results_dir / FAILED_RUN_DIRNAME / f"{filename_base}{FAILED_RUN_SUFFIX}"


def build_failed_run_artifact(result: Any) -> dict[str, Any]:
    details = getattr(result, "validation_details", None)
    artifact: dict[str, Any] = {
        "artifact_type": FAILED_RUN_ARTIFACT_TYPE,
        "artifact_version": FAILED_RUN_ARTIFACT_VERSION,
        "validation_status": result.validation_status,
        "failure_summary": validation_failure_summary(result),
        "validation_details": json.loads(json.dumps(details, default=str)) if details is not None else None,
        "result": build_result_payload(result, sanitize_platform_secrets=False),
    }
    plans = build_plans_payload(result)
    if plans:
        artifact["plans"] = plans
    return _redact_usernames(artifact)


def write_failed_run_artifact(result: Any, results_dir: Path, filename_base: str) -> Path:
    path = failed_run_artifact_path(results_dir, filename_base)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(canonical_json_text(build_failed_run_artifact(result)), encoding="utf-8")
    return path
