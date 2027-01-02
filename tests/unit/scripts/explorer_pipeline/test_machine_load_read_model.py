from __future__ import annotations

import copy
import json
from pathlib import Path

import duckdb
import pytest

from _project.scripts.explorer_pipeline.contract import (
    EXPLORER_MACHINE_LOAD_READ_MODEL_VERSION,
    EXPLORER_TIMING_METHOD_READ_MODEL_VERSION,
    MACHINE_LOAD_RESULT_COLUMNS,
)
from _project.scripts.explorer_pipeline.corpus_outcome import machine_load_columns
from _project.scripts.explorer_pipeline.pipeline import ExplorerPipeline
from tests.unit.scripts.explorer_pipeline.conftest import MINIMAL_BUNDLE

pytestmark = [pytest.mark.unit, pytest.mark.medium]

_COLUMNS = [name for name, _ in MACHINE_LOAD_RESULT_COLUMNS]
_UNKNOWN = dict.fromkeys(_COLUMNS)


def _environment(load: object, cpu_count: object = 4, use: object = None) -> dict:
    return {
        "environment": {
            "client_host": {"cpu_count": cpu_count},
            "host_load": {"start": {"load_average": load}, "end": {"load_average": [9.0, 9.0, 9.0]}},
            "query_phase_cpu": use,
        }
    }


def test_start_load_is_divided_by_cpu_count_and_a_measured_zero_is_kept() -> None:
    columns = machine_load_columns(
        _environment([6.0, 0.0, 1.0], use={"other_programs_cores": 0.0, "unknown_reason": None})
    )

    assert columns == {
        "start_load_1m_per_cpu": 1.5,
        "start_load_5m_per_cpu": 0.0,
        "other_programs_cores": 0.0,
        "other_programs_unknown_reason": None,
    }


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"environment": {"cpu_count": 4}},
        _environment(None),
        _environment([1.0]),
        _environment([True, -1.0, 2.0]),
        _environment([float("nan"), float("inf"), 2.0]),
        _environment([1.0, 1.0, 1.0], cpu_count=0),
        _environment([1.0, 1.0, 1.0], cpu_count=None),
    ],
)
def test_missing_or_invalid_readings_are_unknown(data: dict) -> None:
    assert machine_load_columns(data) == _UNKNOWN


@pytest.mark.parametrize("nested", [True, False])
def test_windows_zero_placeholder_does_not_imply_an_idle_host(nested: bool) -> None:
    data = _environment([0.0, 0.0, 0.0])
    host = data["environment"]["client_host"] if nested else data["environment"]
    host["os"] = "Windows 11"
    assert machine_load_columns(data) == _UNKNOWN
    host["os"] = "Linux"
    assert machine_load_columns(data)["start_load_1m_per_cpu"] == 0.0


@pytest.mark.parametrize("reason", ["engine_outside_benchbox", "query_phase_too_short"])
def test_an_unknown_reason_is_reported_without_a_core_estimate(reason: str) -> None:
    columns = machine_load_columns(
        {"environment": {"query_phase_cpu": {"other_programs_cores": 2.0, "unknown_reason": reason}}}
    )

    assert columns == {**_UNKNOWN, "other_programs_unknown_reason": reason}


def _build(base: Path, read_model_version: int) -> Path:
    bundles = base / "data" / "bundles"
    bundles.mkdir(parents=True)
    payload = copy.deepcopy(MINIMAL_BUNDLE)
    payload["environment"] = {
        **payload.get("environment", {}),
        "cpu_count": 8,
        "host_load": {"start": {"load_average": [4.0, 2.0, 1.0]}},
        "query_phase_cpu": {"other_programs_cores": 0.75, "unknown_reason": None},
    }
    (bundles / f"{payload['run']['id']}.json").write_text(json.dumps(payload), encoding="utf-8")
    ExplorerPipeline().run(base / "data", base / "out", read_model_version=read_model_version)
    return base / "out" / "results.duckdb"


@pytest.mark.parametrize("relation", ["results", "result_detail_metrics"])
def test_the_snapshot_carries_machine_load(tmp_path: Path, relation: str) -> None:
    database = _build(tmp_path, EXPLORER_MACHINE_LOAD_READ_MODEL_VERSION)

    with duckdb.connect(str(database), read_only=True) as con:
        rows = con.execute(f"SELECT {', '.join(_COLUMNS)} FROM {relation}").fetchall()

    assert rows == [(0.5, 0.25, 0.75, None)]


def test_the_previous_read_model_has_no_machine_load(tmp_path: Path) -> None:
    database = _build(tmp_path, EXPLORER_TIMING_METHOD_READ_MODEL_VERSION)

    with duckdb.connect(str(database), read_only=True) as con:
        columns = {row[0] for row in con.execute("DESCRIBE results").fetchall()}

    assert columns.isdisjoint(_COLUMNS)
