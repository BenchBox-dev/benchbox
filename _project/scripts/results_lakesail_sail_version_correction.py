#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

CHECKOUT_ROOT = Path(__file__).resolve().parents[2]
if str(CHECKOUT_ROOT) not in sys.path:
    sys.path.insert(0, str(CHECKOUT_ROOT))

from _project.scripts.explorer_pipeline.transformer import BundleTransformer
from _project.scripts.results_explorer_corpus_migrate import (
    _atomic_write,
    _load_json,
    _manifest_path,
    _queue_write,
    _semantic_signature,
    _sha256,
)
from benchbox.core.results.canonical_json import canonical_json_bytes
from benchbox.validation.bundle import discover_bundles

BUNDLES_DIR = Path("results-data/bundles")
DEFAULT_RECORD = BUNDLES_DIR / "lakesail-sail-version-correction.manifest.json"
STATUS = "inferred"
PIN = "docker/lakesail PYSAIL_VERSION on origin/develop at the run's date"

CORRECTIONS: dict[str, tuple[str, str]] = {
    "tpcds_obt_sf001_lakesail_sql_20261111_110322_a1896614.json": (
        "0.7.1",
        f"{PIN}; results-data/CORPUS_NOTES.md names PySail 0.7.1 for this bundle",
    ),
    "tpcds_obt_sf001_lakesail_sql_20261209_234747_07386ab2.json": ("0.7.1", PIN),
    "tpcds_obt_sf01_lakesail_sql_20261117_201241_312e8b59.json": ("0.7.1", PIN),
    "tpcds_obt_sf01_lakesail_sql_20261209_234826_b93c5816.json": ("0.7.1", PIN),
    "tpch_sf001_lakesail_sql_20261210_190429_bee07cb2.json": ("0.7.1", PIN),
    "tpch_sf001_lakesail_sql_20260825_092257_ede75588.json": ("0.6.2", PIN),
}

REASON = (
    "LakeSail bundles recorded the Spark version that the Sail server reports as the platform version. "
    "No run recorded the Sail version, so the platform version now holds the version inferred afterwards "
    "from the repository's Sail pin at the run's date, marked inferred. platform.client_version keeps the "
    "Spark client version."
)


def _correct(data: dict[str, Any], version: str) -> tuple[dict[str, Any], str | None]:
    out = json.loads(json.dumps(data))
    platform = out["platform"]
    previous = platform.get("version")
    if previous == version and platform.get("engine_version_source") == STATUS:
        return out, None
    platform["version"] = version
    platform["engine_version"] = version
    platform["engine_version_source"] = STATUS
    return out, previous


def correct(*, bundles_dir: Path, write: bool, record_path: Path) -> dict[str, Any]:
    transformer = BundleTransformer()
    entries: list[dict[str, Any]] = []
    pending_writes: list[tuple[Path, bytes]] = []
    found: set[str] = set()

    for bundle_path in discover_bundles(bundles_dir):
        if bundle_path.name not in CORRECTIONS:
            continue
        found.add(bundle_path.name)
        version, basis = CORRECTIONS[bundle_path.name]
        data, raw = _load_json(bundle_path)
        if not isinstance(data, dict) or data["platform"]["name"] != "LakeSail":
            raise ValueError(f"not a LakeSail bundle: {bundle_path}")
        corrected, previous = _correct(data, version)
        if previous is None:
            continue
        unversioned = {**corrected, "platform": {**corrected["platform"], "version": previous}}
        if _semantic_signature(data) != _semantic_signature(unversioned):
            raise ValueError(f"semantic fields changed during Sail version correction: {bundle_path}")

        corrected_raw = canonical_json_bytes(corrected)
        old_hash, new_hash = _sha256(raw), _sha256(corrected_raw)

        manifest = _manifest_path(bundle_path)
        manifest_changed = False
        if manifest is not None:
            manifest_raw = manifest.read_bytes()
            if json.loads(manifest_raw).get("bundle_hash") != old_hash:
                raise ValueError(f"manifest bundle_hash does not match the bundle before correction: {manifest}")
            _queue_write(
                manifest, manifest_raw.replace(old_hash.encode(), new_hash.encode(), 1), pending_writes, write=write
            )
            manifest_changed = True

        _queue_write(bundle_path, corrected_raw, pending_writes, write=write)
        entries.append(
            {
                "file": bundle_path.relative_to(bundles_dir).as_posix(),
                "old_version": previous,
                "new_version": version,
                "status": STATUS,
                "basis": basis,
                "spark_client_version": data["platform"].get("client_version"),
                "old_sha256": old_hash,
                "new_sha256": new_hash,
                "old_result_id": transformer.result_id_from_bundle(bundle_path, data=data, raw=raw),
                "new_result_id": transformer.result_id_from_bundle(bundle_path, data=corrected, raw=corrected_raw),
                "manifest_updated": manifest_changed,
            }
        )

    missing = sorted(set(CORRECTIONS) - found)
    if missing:
        raise ValueError(f"bundles to correct are missing: {missing}")
    entries.sort(key=lambda entry: entry["file"])
    summary = {
        "reason": REASON,
        "bundles": entries,
        "totals": {
            "corrected": len(entries),
            "manifests_updated": sum(1 for entry in entries if entry["manifest_updated"]),
        },
    }

    if write and pending_writes:
        if record_path.exists():
            raise FileExistsError(
                f"refusing to correct bundles while preserving an existing correction record: {record_path}"
            )
        for path, payload in pending_writes:
            _atomic_write(path, payload)
        _atomic_write(record_path, (json.dumps(summary, indent=2, sort_keys=True) + "\n").encode())
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Record the inferred Sail version in LakeSail bundles. Default mode is a dry run."
    )
    parser.add_argument("--bundles-dir", type=Path, default=BUNDLES_DIR)
    parser.add_argument("--record", type=Path, default=DEFAULT_RECORD)
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()
    summary = correct(bundles_dir=args.bundles_dir, write=args.write, record_path=args.record)
    mode = "write" if args.write else "dry run"
    print(f"{mode}: {summary['totals']['corrected']} bundles corrected")
    return 0


if __name__ == "__main__":
    sys.exit(main())
