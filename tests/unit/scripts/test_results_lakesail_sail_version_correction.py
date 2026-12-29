from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from _project.scripts.results_lakesail_sail_version_correction import CORRECTIONS, correct
from benchbox.core.results.canonical_json import canonical_json_bytes

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _bundle() -> dict[str, object]:
    return {
        "version": "2.0",
        "benchmark": {"id": "tpch", "scale_factor": 0.01, "test_type": "power", "name": "TPC-H"},
        "platform": {"name": "LakeSail", "version": "4.2.0", "client_version": "4.2.0"},
        "run": {"id": "run-1", "timestamp": "2026-12-10T19:04:29", "total_duration_ms": 42},
        "summary": {"validation": "passed", "queries": 1, "tpc_metrics": {}},
        "queries": [{"id": "q1", "ms": 42, "status": "SUCCESS", "run_type": "measurement"}],
    }


def _write_all(directory: Path) -> None:
    for name in CORRECTIONS:
        raw = canonical_json_bytes(_bundle())
        (directory / name).write_bytes(raw)
        (directory / f"{Path(name).stem}.manifest.json").write_bytes(
            canonical_json_bytes({"bundle_file": name, "bundle_hash": hashlib.sha256(raw).hexdigest()})
        )


def test_write_marks_the_version_inferred_and_keeps_the_client_version(tmp_path: Path) -> None:
    _write_all(tmp_path)
    record = tmp_path / "record.json"

    summary = correct(bundles_dir=tmp_path, write=True, record_path=record)

    name = "tpch_sf001_lakesail_sql_20260825_092257_ede75588.json"
    platform = json.loads((tmp_path / name).read_text(encoding="utf-8"))["platform"]
    assert (platform["version"], platform["engine_version_source"], platform["client_version"]) == (
        "0.6.2",
        "inferred",
        "4.2.0",
    )
    sidecar = json.loads((tmp_path / f"{Path(name).stem}.manifest.json").read_text(encoding="utf-8"))
    assert sidecar["bundle_hash"] == hashlib.sha256((tmp_path / name).read_bytes()).hexdigest()
    assert summary["totals"]["corrected"] == len(CORRECTIONS)
    assert {entry["old_version"] for entry in summary["bundles"]} == {"4.2.0"}
    assert record.is_file()
    assert correct(bundles_dir=tmp_path, write=False, record_path=record)["totals"]["corrected"] == 0


def test_dry_run_changes_nothing(tmp_path: Path) -> None:
    _write_all(tmp_path)
    before = {path: path.read_bytes() for path in tmp_path.iterdir()}

    correct(bundles_dir=tmp_path, write=False, record_path=tmp_path / "record.json")

    assert {path: path.read_bytes() for path in tmp_path.iterdir()} == before
