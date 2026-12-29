from __future__ import annotations

import copy
import json
import sys
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from benchbox.core.results.models import BenchmarkResults
from benchbox.core.results.schema import build_result_payload
from benchbox.core.tpcdi.ci_cells import CiCell
from benchbox.core.tpcdi.schema import CORE_TABLES
from tests.fixtures.tpcdi_result import complete_payload

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / "scripts" / "tpcdi"))
import check_sf3_evidence

pytestmark = [pytest.mark.unit, pytest.mark.fast]

CELL = CiCell("duckdb", "duckdb", "sql", None, ())


def _evidence(tmp_path: Path, payload: dict, tables: list[str], audit_seconds: float) -> str:
    directory = tmp_path / "duckdb"
    (directory / "results").mkdir(parents=True)
    (directory / "export").mkdir()
    (directory / "results" / "result.json").write_text(json.dumps(payload), encoding="utf-8")
    manifest = {"tables": {name: {} for name in tables}}
    (directory / "export" / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    log = f"TPC-DI automated audit finished in {audit_seconds} seconds\n"
    (directory / "run.log").write_text(log, encoding="utf-8")
    return str(tmp_path)


@pytest.mark.parametrize(
    ("change", "tables_missing", "audit_seconds", "refused"),
    [
        (None, 0, 12.0, False),
        (lambda payload: payload["benchmark"]["tpcdi"]["etl"].update(platform="datafusion"), 0, 12.0, True),
        (lambda payload: payload.setdefault("config", {}).update(mode="dataframe"), 0, 12.0, True),
        (lambda payload: payload["benchmark"]["tpcdi"]["audit"].update(engine="export_reader"), 0, 12.0, True),
        (None, 1, 12.0, True),
        (None, 0, 7200.5, True),
    ],
    ids=["as-run", "swapped-engine", "swapped-mode", "wrong-role", "missing-table", "slow-audit"],
)
def test_evidence_is_accepted_only_for_the_cell_that_ran(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change, tables_missing: int, audit_seconds: float, refused: bool
) -> None:
    payload = complete_payload(3)
    if change:
        change(payload)
    tables = [table["name"] for table in CORE_TABLES.values()][tables_missing:]
    root = _evidence(tmp_path, payload, tables, audit_seconds)
    monkeypatch.setattr(check_sf3_evidence, "cells_for", lambda engine: [CELL])

    if refused:
        with pytest.raises(AssertionError):
            check_sf3_evidence.main(root, 3.0)
    else:
        assert check_sf3_evidence.main(root, 3.0) == 0


@pytest.mark.parametrize(
    ("stated", "qualified"), [("1.8.0", True), ("1.8.0-rc1", False), ("1.6.0", False), (None, False)]
)
def test_velox_evidence_needs_the_gluten_version_the_running_server_states(monkeypatch, stated, qualified):
    pytest.importorskip("pyspark")
    from benchbox.platforms import velox

    monkeypatch.setattr(velox, "SparkSession", MagicMock())
    adapter = velox.VeloxAdapter(_deployment_selector="remote", endpoint="sc://remote:50051", gluten_version="1.8.0")
    connection = MagicMock()
    connection.version = "4.0.2"
    connection.conf.get.side_effect = lambda key, default=None: default
    connection.sql.return_value.collect.return_value = [(stated or "<unknown>",)]
    result = BenchmarkResults(
        benchmark_name="TPC-DI",
        platform="Velox",
        scale_factor=3,
        execution_id="run",
        timestamp=datetime(2026, 1, 1),
        duration_seconds=1.0,
        total_queries=1,
        successful_queries=1,
        failed_queries=0,
        platform_info=adapter.get_platform_info(connection),
    )
    written = build_result_payload(result)["platform"]
    cell = check_sf3_evidence.cells_for("velox")[-1]
    payload = copy.deepcopy(complete_payload(3))
    payload["platform"] = written
    block = payload["benchmark"]["tpcdi"]
    block["etl"]["platform"] = cell.platform
    block["audit"]["engine"] = "sut"
    payload["benchmark"]["tpcdi"] = block

    assert written["version"] == "4.0.2"
    if qualified:
        check_sf3_evidence.check_identity(cell, payload, block)
    else:
        with pytest.raises(AssertionError, match="1\\.8\\.0"):
            check_sf3_evidence.check_identity(cell, payload, block)
