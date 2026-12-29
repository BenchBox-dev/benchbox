#!/usr/bin/env python3

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

CHECKOUT_ROOT = Path(__file__).resolve().parents[2]
if str(CHECKOUT_ROOT) not in sys.path:
    sys.path.insert(0, str(CHECKOUT_ROOT))

from _project.scripts.explorer_pipeline.transformer import BundleTransformer
from benchbox.core.results.anonymization import (
    AnonymizationConfig,
    AnonymizationManager,
    MissingPublicPseudonymSaltError,
    anonymize_applied_tuning_payload,
    public_pseudonym_salt_path,
    resolve_public_pseudonym_salt,
)
from benchbox.core.results.canonical_json import canonical_companion_bytes, canonical_json_bytes
from benchbox.core.results.query_normalizer import normalize_query_id
from benchbox.core.results.schema_policy import unique_result_fields
from benchbox.validation.bundle import (
    SQL_TRANSLATOR_VERSION_KEY,
    _find_manifest_path,
    attested_translator_version,
    find_public_path_leaks,
    is_primary_bundle_file,
    unanonymized_plans_findings,
    unanonymized_tuning_findings,
    verify_source_hashes,
)

BUNDLES_DIR = Path("results-data/bundles")
DEFAULT_MANIFEST = BUNDLES_DIR / "path-privacy-migration.manifest.json"
COMPANION_SUFFIXES = (".plans.json", ".tuning.json", ".applied.json")
MIGRATION = "results-explorer-public-path-privacy-v1"
STRUCTURAL_MANIFEST_KEYS = frozenset({"bundle_file", "bundle_hash", "companion_hashes"})


CLI_DESCRIPTION = (
    "Deterministically migrate curated Explorer bundles to the public path contract.\n"
    "\n"
    "The default mode is a dry run.  ``--write`` atomically rewrites primary bundles,\n"
    "JSON companions, and their manifests with the same public anonymizer used by the\n"
    "Explorer publication boundary.  A migration manifest records old/new hashes and\n"
    "result IDs without copying any private value into the audit artifact.\n"
)


def _sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _atomic_write(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass


def _queue_write(path: Path, payload: bytes, pending_writes: list[tuple[Path, bytes]], *, write: bool) -> None:
    if write:
        pending_writes.append((path, payload))


def _load_json(path: Path) -> tuple[Any, bytes]:
    raw = path.read_bytes()
    return json.loads(raw, object_pairs_hook=unique_result_fields), raw


def _failed_queries(errors: Any) -> int | None:
    if errors is None:
        return 0
    if isinstance(errors, dict):
        return len({normalize_query_id(key) for key in errors})
    if isinstance(errors, str):
        return int(bool(errors))
    if not isinstance(errors, list):
        return None
    ids: set[str] = set()
    for error in errors:
        query_id = error.get("query_id") if isinstance(error, dict) else None
        if type(query_id) not in (int, str) or not str(query_id).strip():
            return 1 if len(errors) == 1 else None
        ids.add(normalize_query_id(query_id))
    return len(ids)


def _check_plan_projection(path: Path, original: Any, public: Any) -> None:
    if not isinstance(original, dict):
        return
    for field in ("errors", "queries"):
        source = original.get(field)
        if isinstance(source, dict):
            projected = public.get(field) if isinstance(public, dict) else None
            if not isinstance(projected, dict) or projected.keys() != source.keys():
                raise ValueError(f"unsafe query ID in plan {field} map: {path.name}")
    if "capture_failures" in original:
        failures = original["capture_failures"]
        if type(failures) is not int or any(failures != _failed_queries(p.get("errors")) for p in (original, public)):
            raise ValueError(f"inconsistent or ambiguous plan failure count: {path.name}")
    if "plans_captured" in original:
        queries = original.get("queries", {})
        count = original["plans_captured"]
        if (
            not isinstance(queries, dict)
            or type(count) is not int
            or count != len({normalize_query_id(key.partition("#")[0]) for key in queries})
        ):
            raise ValueError(f"inconsistent captured plan count: {path.name}")


def _check_public_result(path: Path, original: dict[str, Any], public: dict[str, Any], primary: dict[str, Any]) -> None:
    if public is not primary:
        _check_plan_projection(path, original, public)
    _check_plan_projection(path, original.get("plans"), public.get("plans"))
    if find_public_path_leaks(public):
        raise ValueError(f"result failed the public path check: {path.name}")
    if unanonymized_plans_findings(public, primary=primary) or unanonymized_tuning_findings(public):
        raise ValueError(f"result failed the public diagnostic check: {path.name}")


def _public_primary(data: dict[str, Any], manager: AnonymizationManager) -> dict[str, Any]:
    platform = data.get("platform")
    tuning = platform.get("tuning") if isinstance(platform, dict) else None
    if isinstance(tuning, dict) and tuning.get("applied") is not None:
        _require_applied_structure(tuning["applied"])
    public = manager.anonymize_result_payload(data)
    if isinstance(tuning, dict) and tuning.get("requested") is not None:
        if not isinstance(tuning["requested"], dict):
            raise ValueError("expected a requested tuning object")
        requested = manager.anonymize_tuning_payload({"requested": tuning["requested"]})
        public["platform"]["tuning"]["requested"] = requested["requested"]
    return public


def _require_applied_structure(applied: Any) -> None:
    if not isinstance(applied, dict):
        raise ValueError("expected an applied tuning object")
    receipt = applied.get("receipt")
    if receipt is not None and not isinstance(receipt, dict):
        raise ValueError("expected an applied receipt object")
    drift = applied.get("drift_check")
    if drift is not None and not isinstance(drift, dict):
        raise ValueError("expected a drift check object")
    for section, keys in (
        (applied, ("statements", "dropped", "satisfied")),
        (receipt or {}, ("entries", "observed", "dropped")),
    ):
        for key in keys:
            entries = section.get(key)
            if entries is not None and (
                not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries)
            ):
                raise ValueError(f"expected a list of applied objects in {key}")


def _public_companion_payload(path: Path, payload: Any, manager: AnonymizationManager, primary: dict[str, Any]) -> Any:
    if isinstance(payload, dict) and "run_id" in payload:
        run = primary.get("run")
        if not isinstance(run, dict) or not run.get("id") or payload["run_id"] != run["id"]:
            raise ValueError(f"companion run_id does not match the primary: {path.name}")
    name = path.name.lower()
    if not name.endswith(".plans.json"):
        if name.endswith(".tuning.json") and isinstance(payload, dict):
            public = manager.anonymize_tuning_payload(payload)
        elif name.endswith(".applied.json") and isinstance(payload, dict):
            _require_applied_structure(payload)
            public = manager.anonymize_result_payload(anonymize_applied_tuning_payload(payload))
        else:
            raise ValueError(f"expected a JSON object in {path.name}")
        _check_public_result(path, payload, public, primary)
        return public
    if not isinstance(payload, dict):
        raise ValueError(f"expected a plan companion object: {path.name}")
    public = manager.anonymize_result_payload(payload, plan_primary=primary)
    _check_public_result(path, payload, public, primary)
    return public


def _archive_inputs(directory: Path) -> list[tuple[Path, dict[str, Path]]]:
    directories: dict[Path, dict[str, Path]] = {}
    bundles = []
    for path in sorted(directory.rglob("*")):
        name = path.name.lower()
        if not name.endswith(".json"):
            continue
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"expected a regular non-symlink JSON file: {path.name}")
        files = directories.setdefault(path.parent, {})
        if name in files:
            raise ValueError("ambiguous case-insensitive bundle filenames")
        files[name] = path
        if is_primary_bundle_file(path):
            bundles.append((path, files))
    for files in directories.values():
        _check_archive_bindings(files)
    return bundles


def _is_archive_ledger(manifest: dict[str, Any]) -> bool:
    if any(key in manifest for key in ("bundle_file", "bundle_hash", "companion_hashes")):
        return False
    if manifest.get("migration") == MIGRATION:
        return True
    return (
        isinstance(manifest.get("bundles"), list)
        and isinstance(manifest.get("totals"), dict)
        and any(isinstance(manifest.get(key), str) and manifest[key].strip() for key in ("attestation", "reason"))
    )


def _check_archive_bindings(files: dict[str, Path]) -> None:
    for name, path in files.items():
        suffix = next((item for item in COMPANION_SUFFIXES if name.endswith(item)), None)
        if suffix:
            primary = files.get(name.removesuffix(suffix) + ".json")
        elif name == "submission-manifest.json" or name.endswith(".manifest.json"):
            manifest, _ = _load_json(path)
            if not isinstance(manifest, dict):
                raise ValueError(f"expected a manifest object: {path.name}")
            if name != "submission-manifest.json" and _is_archive_ledger(manifest):
                continue
            filename = manifest.get("bundle_file")
            primary = files.get(filename.lower()) if isinstance(filename, str) else None
            if primary and _manifest_path(primary) != path:
                raise ValueError(f"submission manifest does not cover its primary: {path.name}")
        else:
            continue
        if primary is None or not is_primary_bundle_file(primary):
            raise ValueError(f"archive file does not cover an existing primary: {path.name}")


def _companion_paths(bundle_path: Path, files: dict[str, Path]) -> list[Path]:
    companions = []
    for suffix in COMPANION_SUFFIXES:
        expected = bundle_path.stem + suffix
        path = files.get(expected.lower())
        if path is not None:
            if path.name != expected:
                raise ValueError(f"expected canonical companion filename: {expected}")
            companions.append(path)
    return companions


def _manifest_path(bundle_path: Path, *, plan_changed: bool = False) -> Path | None:
    manifest = _find_manifest_path(bundle_path)
    if manifest and manifest.is_file():
        return manifest
    if plan_changed:
        raise ValueError(f"plan migration requires a submission manifest: {bundle_path.name}")
    return None


def _sanitize_manifest(
    payload: dict[str, Any], manager: AnonymizationManager, companion_hashes: dict[str, str]
) -> dict[str, Any]:
    sanitized: dict[str, Any] = {}
    for key, value in payload.items():
        if key in STRUCTURAL_MANIFEST_KEYS:
            sanitized[key] = value
            continue
        if key == SQL_TRANSLATOR_VERSION_KEY:
            sanitized[key] = attested_translator_version(payload)
            continue
        walked = manager.anonymize_result_payload({key: value})
        if key in walked:
            sanitized[key] = walked[key]
    if companion_hashes:
        sanitized["companion_hashes"] = companion_hashes
    if find_public_path_leaks(sanitized):
        raise ValueError("submission manifest failed the public path check")
    return sanitized


def _semantic_signature(data: dict[str, Any]) -> dict[str, Any]:
    benchmark = data.get("benchmark") if isinstance(data.get("benchmark"), dict) else {}
    platform = data.get("platform") if isinstance(data.get("platform"), dict) else {}
    run = data.get("run") if isinstance(data.get("run"), dict) else {}
    summary = data.get("summary") if isinstance(data.get("summary"), dict) else {}
    raw_queries = data.get("queries")
    queries: list[dict[str, Any]] = (
        [query for query in raw_queries if isinstance(query, dict)] if isinstance(raw_queries, list) else []
    )
    return {
        "benchmark": {key: benchmark.get(key) for key in ("id", "scale_factor", "test_type", "name")},
        "platform": {key: platform.get(key) for key in ("name", "version")},
        "run": {key: run.get(key) for key in ("id", "timestamp", "total_duration_ms")},
        "summary": {
            "validation": summary.get("validation"),
            "queries": summary.get("queries"),
            "tpc_metrics": summary.get("tpc_metrics"),
        },
        "queries": [{key: query.get(key) for key in ("id", "ms", "status", "run_type")} for query in queries],
    }


def _write_audit_manifest(path: Path, manifest: dict[str, Any]) -> None:
    if not path.exists():
        _atomic_write(path, canonical_json_bytes(manifest))
        return
    existing = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(existing, dict) or existing.get("migration") != manifest["migration"]:
        raise FileExistsError(f"refusing to overwrite an existing migration manifest: {path}")
    summary = manifest["summary"]
    counts = ("changed_bundles", "companion_changes", "manifest_changes")
    detail = ", ".join(f"{name}={summary[name]}" for name in counts if summary[name])
    if detail:
        raise FileExistsError(
            f"existing migration manifest requires a new --manifest path for changed input ({detail}): {path}"
        )


def migrate(*, bundles_dir: Path, write: bool, manifest_path: Path) -> dict[str, Any]:
    manager = AnonymizationManager(AnonymizationConfig.from_public_environ(require_salt=True))
    if resolve_public_pseudonym_salt() is None:
        print(
            f"Using the pseudonym salt file {public_pseudonym_salt_path()}; set BENCHBOX_MACHINE_ID_SALT to override.",
            file=sys.stderr,
        )
    transformer = BundleTransformer()
    entries: list[dict[str, Any]] = []
    pending_writes: list[tuple[Path, bytes]] = []
    if bundles_dir.is_symlink() or manifest_path.is_symlink():
        raise ValueError("expected non-symlink archive and migration manifest paths")
    for bundle_path, files in _archive_inputs(bundles_dir):
        data, raw = _load_json(bundle_path)
        if not isinstance(data, dict):
            raise ValueError(f"primary bundle must be an object: {bundle_path}")
        public_data = _public_primary(data, manager)
        if _semantic_signature(data) != _semantic_signature(public_data):
            raise ValueError(f"semantic fields changed during privacy migration: {bundle_path}")
        _check_public_result(bundle_path, data, public_data, public_data)
        public_raw = canonical_json_bytes(public_data)
        old_result_id = transformer.result_id_from_bundle(bundle_path, data=data, raw=raw)
        new_result_id = transformer.result_id_from_bundle(bundle_path, data=public_data, raw=public_raw)

        companion_changes: list[dict[str, str]] = []
        primary_hash = _sha256(raw)
        public_hash = _sha256(public_raw)
        original_hashes: dict[str, str] = {}
        companion_new_hashes: dict[str, str] = {}
        for companion in _companion_paths(bundle_path, files):
            companion_data, companion_raw = _load_json(companion)
            public_companion = _public_companion_payload(companion, companion_data, manager, public_data)
            public_companion_raw = (
                companion_raw
                if companion.name.endswith(".plans.json") and public_companion == companion_data
                else canonical_companion_bytes(companion.name, public_companion)
            )
            original_hashes[companion.name] = _sha256(companion_raw)
            if companion_raw == public_companion_raw:
                companion_new_hashes[companion.name] = original_hashes[companion.name]
            else:
                companion_new_hashes[companion.name] = _sha256(public_companion_raw)
                companion_changes.append(
                    {
                        "file": companion.name,
                        "old_sha256": original_hashes[companion.name],
                        "new_sha256": companion_new_hashes[companion.name],
                    }
                )
                _queue_write(companion, public_companion_raw, pending_writes, write=write)

        plan_changed = any(change["file"].lower().endswith(".plans.json") for change in companion_changes)
        manifest = _manifest_path(bundle_path, plan_changed=plan_changed)
        manifest_change: dict[str, str] | None = None
        if manifest is not None:
            manifest_data, manifest_raw = _load_json(manifest)
            if not isinstance(manifest_data, dict) or manifest_data.get("bundle_file") != bundle_path.name:
                raise ValueError(f"submission manifest does not cover {bundle_path.name}")
            verify_source_hashes(manifest_data, primary_hash, original_hashes)
            public_manifest = _sanitize_manifest(manifest_data, manager, companion_new_hashes)
            public_manifest["bundle_hash"] = public_hash
            public_manifest_raw = (
                manifest_raw if public_manifest == manifest_data else canonical_json_bytes(public_manifest)
            )
            if manifest_raw != public_manifest_raw:
                manifest_change = {
                    "file": manifest.name,
                    "old_sha256": _sha256(manifest_raw),
                    "new_sha256": _sha256(public_manifest_raw),
                }
                _queue_write(manifest, public_manifest_raw, pending_writes, write=write)

        if raw != public_raw:
            _queue_write(bundle_path, public_raw, pending_writes, write=write)

        entries.append(
            {
                "file": bundle_path.relative_to(bundles_dir).as_posix(),
                "old_sha256": primary_hash,
                "new_sha256": public_hash,
                "old_result_id": old_result_id,
                "new_result_id": new_result_id,
                "changed": raw != public_raw,
                "companion_changes": companion_changes,
                "manifest_change": manifest_change,
            }
        )

    entries.sort(key=lambda entry: entry["file"])
    changed = sum(1 for entry in entries if entry["changed"])
    manifest = {
        "schema_version": "1",
        "migration": MIGRATION,
        "bundles": entries,
        "summary": {
            "total_bundles": len(entries),
            "changed_bundles": changed,
            "unchanged_bundles": len(entries) - changed,
            "result_id_changes": sum(entry["old_result_id"] != entry["new_result_id"] for entry in entries),
            "companion_changes": sum(len(entry["companion_changes"]) for entry in entries),
            "manifest_changes": sum(entry["manifest_change"] is not None for entry in entries),
        },
    }
    if write:
        _write_audit_manifest(manifest_path, manifest)
        for path, payload in pending_writes:
            _atomic_write(path, payload)
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=CLI_DESCRIPTION)
    parser.add_argument("--bundles-dir", type=Path, default=BUNDLES_DIR)
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--write", action="store_true", help="rewrite bundles and companions atomically")
    args = parser.parse_args(argv)
    try:
        result = migrate(bundles_dir=args.bundles_dir, write=args.write, manifest_path=args.manifest)
    except MissingPublicPseudonymSaltError as exc:
        raise SystemExit(str(exc)) from exc
    print(json.dumps({"mode": "write" if args.write else "dry-run", **result["summary"]}, sort_keys=True))
    if not args.write:
        print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
