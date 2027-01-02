from __future__ import annotations

import copy
import json
from pathlib import Path

import duckdb
import pytest

from _project.scripts.explorer_pipeline.contract import (
    EXPLORER_TABLE_MODE_READ_MODEL_VERSION,
    EXPLORER_TIMING_METHOD_READ_MODEL_VERSION,
)
from _project.scripts.explorer_pipeline.pipeline import ExplorerPipeline
from tests.unit.scripts.explorer_pipeline.conftest import MINIMAL_BUNDLE

pytestmark = [pytest.mark.unit, pytest.mark.medium]

LEGACY_TIMING_METHOD = 1
RECORDED_TIMING_METHODS = {"not-recorded": None, "query-only": 3, "current": 4}


def _build(base: Path, read_model_version: int) -> Path:
    bundles = base / "data" / "bundles"
    bundles.mkdir(parents=True)
    for run_id, timing_method in RECORDED_TIMING_METHODS.items():
        payload = copy.deepcopy(MINIMAL_BUNDLE)
        payload["run"]["id"] = run_id
        if timing_method is not None:
            payload["run"]["timing_method"] = timing_method
        (bundles / f"{run_id}.json").write_text(json.dumps(payload), encoding="utf-8")
    ExplorerPipeline().run(base / "data", base / "out", read_model_version=read_model_version)
    return base / "out" / "results.duckdb"


@pytest.mark.parametrize("relation", ["results", "result_detail_metrics"])
def test_each_result_carries_the_timing_method_it_was_measured_with(tmp_path: Path, relation: str) -> None:
    database = _build(tmp_path, EXPLORER_TIMING_METHOD_READ_MODEL_VERSION)

    with duckdb.connect(str(database), read_only=True) as con:
        rows = con.execute(f"SELECT timing_method FROM {relation} ORDER BY timing_method").fetchall()

    assert rows == [(LEGACY_TIMING_METHOD,), (3,), (4,)]


def test_the_previous_read_model_has_no_timing_method(tmp_path: Path) -> None:
    database = _build(tmp_path, EXPLORER_TABLE_MODE_READ_MODEL_VERSION)

    with duckdb.connect(str(database), read_only=True) as con:
        columns = {row[0] for row in con.execute("DESCRIBE results").fetchall()}

    assert "timing_method" not in columns
