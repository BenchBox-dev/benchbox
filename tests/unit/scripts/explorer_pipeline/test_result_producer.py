from __future__ import annotations

import copy
import json
from pathlib import Path

import duckdb
import pytest

from _project.scripts.explorer_pipeline.contract import (
    EXPLORER_PRODUCER_READ_MODEL_VERSION,
    EXPLORER_READ_MODEL_VERSION,
)
from _project.scripts.explorer_pipeline.pipeline import ExplorerPipeline
from tests.unit.scripts.explorer_pipeline.conftest import MINIMAL_BUNDLE

pytestmark = [pytest.mark.unit, pytest.mark.medium]

MANIFESTS = {
    "ci-run": {"producer": "ci"},
    "manual-run": {"producer": " Manual "},
    "unknown-run": {"producer": "somebody"},
    "bare-run": {"result_source": "internal"},
}


def _build(base: Path, read_model_version: int) -> Path:
    bundles_dir = base / "data" / "bundles"
    bundles_dir.mkdir(parents=True)
    for run_id in (*MANIFESTS, "absent-run"):
        payload = copy.deepcopy(MINIMAL_BUNDLE)
        payload["run"]["id"] = run_id
        (bundles_dir / f"{run_id}.json").write_text(json.dumps(payload), encoding="utf-8")
    for run_id, manifest in MANIFESTS.items():
        (bundles_dir / f"{run_id}.manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    output = base / "out"
    ExplorerPipeline().run(
        base / "data", output, bundle_url_prefix="/results/data/bundles", read_model_version=read_model_version
    )
    return output / "results.duckdb"


def test_each_result_carries_its_recorded_producer_and_everything_else_reads_not_recorded(tmp_path: Path) -> None:
    db_path = _build(tmp_path, EXPLORER_PRODUCER_READ_MODEL_VERSION)

    with duckdb.connect(str(db_path), read_only=True) as con:
        rows = con.execute(
            "SELECT producer, count(*) FROM result_producer GROUP BY producer ORDER BY producer"
        ).fetchall()
        total = con.execute("SELECT count(*) FROM results").fetchone()
        version = con.execute("SELECT read_model_version FROM metadata").fetchone()

    assert rows == [("ci", 1), ("manual", 1), ("not_recorded", 3)]
    assert total == (5,)
    assert version == (EXPLORER_PRODUCER_READ_MODEL_VERSION,)


def test_the_default_read_model_has_no_producer_table(tmp_path: Path) -> None:
    db_path = _build(tmp_path, EXPLORER_READ_MODEL_VERSION)

    with duckdb.connect(str(db_path), read_only=True) as con:
        tables = {row[0] for row in con.execute("SHOW TABLES").fetchall()}

    assert "result_producer" not in tables
    assert EXPLORER_READ_MODEL_VERSION < EXPLORER_PRODUCER_READ_MODEL_VERSION
