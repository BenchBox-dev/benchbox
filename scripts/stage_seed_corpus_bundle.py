from __future__ import annotations

import hashlib
import importlib
import json
import os
import sys
from pathlib import Path
from typing import Any

from benchbox.core.results.anonymization import (
    AnonymizationConfig,
    AnonymizationManager,
    MissingPublicPseudonymSaltError,
    anonymize_plans_payload,
    public_pseudonym_salt_path,
    require_public_pseudonym_salt,
    resolve_public_pseudonym_salt,
)
from benchbox.core.results.canonical_json import canonical_companion_text, canonical_json_text
from benchbox.core.results.corpus_rule import sidecar_known_defects, tpcdi_public_refusal
from benchbox.core.results.provenance import PRODUCERS
from benchbox.validation.bundle import (
    KNOWN_DEFECT_IDS,
    export_anonymized_errors,
    find_public_path_leaks,
    unanonymized_plans_findings,
    unanonymized_tuning_findings,
)

RESULTS_DATA = Path(__file__).resolve().parents[1] / "results-data"
sys.path.insert(0, str(RESULTS_DATA))
admission_reason = importlib.import_module("validate_corpus").admission_reason
sys.path.insert(0, str(Path(__file__).resolve().parent))
verifier = importlib.import_module("verify_seed_intake")
guard = importlib.import_module("seed_addition_guard")

PLANS_SUFFIX = ".plans.json"
TUNING_SUFFIX = ".tuning.json"
MANIFEST_SUFFIX = ".manifest.json"
MANIFEST_VERSION = "1.0"
DEFAULT_PRODUCER = "manual"


class StagingError(Exception):
    pass


class PlanRefusal(StagingError):
    pass


def _check_staged_plans(primary: str, plans: str, name: str) -> None:
    try:
        verifier.check_plans(json.loads(primary), json.loads(plans))
    except (verifier.Refusal, KeyError, TypeError, AttributeError, ValueError, RecursionError) as exc:
        raise PlanRefusal(f"{name}: {exc}") from exc


def _write_output(eligible: bool) -> None:
    output_file = os.environ.get("GITHUB_OUTPUT")
    if output_file:
        with Path(output_file).open("a", encoding="utf-8") as output:
            output.write(f"eligible={str(eligible).lower()}\n")


def _write_status(reason: str | None) -> None:
    status_file = os.environ.get("SEED_STATUS_FILE")
    if status_file:
        path = Path(status_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        cell = os.environ.get("SEED_CELL", "unknown cell")
        path.write_text(f"{cell}\t{reason or 'eligible'}\n", encoding="utf-8")


def _warn_ineligible(reason: str, result_file: Path) -> None:
    cell = os.environ.get("SEED_CELL", "unknown cell")
    print(f"::warning title=Seed cell not staged::{cell} was skipped as ineligible ({reason}): {result_file.name}")
    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_file:
        with Path(summary_file).open("a", encoding="utf-8") as summary:
            summary.write(f"- Seed cell `{cell}` was not staged: `{reason}`\n")


def _anonymization_manager() -> AnonymizationManager:
    try:
        salt = require_public_pseudonym_salt()
    except MissingPublicPseudonymSaltError as exc:
        raise StagingError(str(exc)) from exc
    if resolve_public_pseudonym_salt() is None:
        print(
            f"Using the pseudonym salt file {public_pseudonym_salt_path()}; set BENCHBOX_MACHINE_ID_SALT to override.",
            file=sys.stderr,
        )
    return AnonymizationManager(AnonymizationConfig(machine_id_salt=salt))


def anonymize_bundle(payload: dict[str, Any], manager: AnonymizationManager) -> dict[str, Any]:
    working = dict(payload)
    export = working.pop("export", None)
    anonymized = manager.anonymize_result_payload(working)
    anonymized["export"] = {**(export if isinstance(export, dict) else {}), "anonymized": True}
    errors = export_anonymized_errors(anonymized)
    if errors:
        raise StagingError("; ".join(errors))
    return anonymized


def _anonymized_companion(path: Path, manager: AnonymizationManager, primary: dict[str, Any]) -> dict[str, Any]:
    payload: Any = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise StagingError(f"{path.name} is not a JSON object")
    if path.name.endswith(TUNING_SUFFIX):
        payload = manager.anonymize_tuning_payload(payload)
    elif path.name.endswith(PLANS_SUFFIX):
        payload = manager.anonymize_result_payload(payload, plan_primary=primary)
        payload = anonymize_plans_payload(payload, primary=primary)
    else:
        payload = manager.anonymize_result_payload(payload)
    findings = [f"private path leak at {leak}" for leak in sorted(set(find_public_path_leaks(payload)))]
    findings += unanonymized_plans_findings(payload, primary=primary) + unanonymized_tuning_findings(payload)
    if findings:
        raise StagingError(f"{path.name}: " + "; ".join(findings))
    return payload


def stage_seed_bundle(result_file: Path, destination: Path, *, producer: str = DEFAULT_PRODUCER) -> bool:
    payload: Any = json.loads(result_file.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise StagingError(f"{result_file.name} is not a JSON object")
    known_defects = sidecar_known_defects(result_file)
    if not KNOWN_DEFECT_IDS.issuperset(known_defects):
        raise StagingError("Source manifest contains an unrecognized known defect ID")
    reason = admission_reason(payload, result_file)
    if reason is not None:
        _write_status(reason)
        _write_output(False)
        _warn_ineligible(reason, result_file)
        return False

    if producer != verifier.CI_PRODUCER and (unquiet := guard.unproven_quiet_start(payload)):
        raise StagingError(
            f"{result_file.name} {unquiet}, so the results policy does not publish it. Run it again with "
            f"{guard.QUIET_RUN}, which waits for a quiet machine"
        )

    manager = _anonymization_manager()
    public = anonymize_bundle(payload, manager)
    if refusal := tpcdi_public_refusal(public):
        raise StagingError(f"Anonymized bundle is not eligible: {refusal}")
    staged = {result_file.name: public}
    stem = result_file.with_suffix("")
    for suffix in (PLANS_SUFFIX, TUNING_SUFFIX):
        companion = Path(f"{stem}{suffix}")
        if companion.is_file():
            staged[companion.name] = _anonymized_companion(companion, manager, public)

    texts = {name: canonical_companion_text(name, content) for name, content in staged.items()}
    plans_name = f"{stem.name}{PLANS_SUFFIX}"
    if producer == verifier.CI_PRODUCER and plans_name in texts:
        _check_staged_plans(texts[result_file.name], texts[plans_name], plans_name)

    destination.mkdir(parents=True, exist_ok=True)
    written = {}
    for name, text in texts.items():
        (destination / name).write_text(text, encoding="utf-8")
        written[name] = hashlib.sha256(text.encode("utf-8")).hexdigest()
    manifest: dict[str, Any] = {
        "bundle_file": result_file.name,
        "bundle_hash": written.pop(result_file.name),
        "companion_hashes": written,
        "manifest_version": MANIFEST_VERSION,
        "producer": producer,
        "funding": "unspecified",
        "result_source": "internal",
        "submitted_by": "maintainer",
    }
    if known_defects:
        manifest["known_defects"] = known_defects
    manifest_path = destination / f"{result_file.stem}{MANIFEST_SUFFIX}"
    manifest_path.write_text(canonical_json_text(manifest), encoding="utf-8")
    _write_status(None)
    _write_output(True)
    print(f"Staged anonymized bundle to: {destination / result_file.name}")
    return True


def main(arguments: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if arguments is None else arguments
    producer = DEFAULT_PRODUCER
    positional: list[str] = []
    remaining = iter(arguments)
    for argument in remaining:
        if argument == "--producer":
            producer = next(remaining, "")
        else:
            positional.append(argument)
    if len(positional) != 2 or producer not in PRODUCERS:
        raise SystemExit(
            f"usage: stage_seed_corpus_bundle.py [--producer {'|'.join(PRODUCERS)}] RESULT_FILE DESTINATION"
        )
    try:
        stage_seed_bundle(Path(positional[0]), Path(positional[1]), producer=producer)
    except (StagingError, OSError, ValueError) as exc:
        status = "plans_refused" if isinstance(exc, PlanRefusal) else "staging_failed"
        _write_status(f"{status}: {exc}".replace("\t", " ").replace("\n", " "))
        _write_output(False)
        print(f"ERROR cannot stage {positional[0]}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
