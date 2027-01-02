from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from benchbox.platforms.base.connection_lifecycle import DATABASE_MARKER, TUNING_METADATA_TABLE

pytestmark = [pytest.mark.integration, pytest.mark.slow, pytest.mark.live_integration]

_RUN = """
import json
import sys
from pathlib import Path
from types import SimpleNamespace

from benchbox import TransactionPrimitives
from benchbox.core.tuning.interface import UnifiedTuningConfiguration
from benchbox.platforms.spark import SparkAdapter


def load(adapter, root):
    data = root / "orders.tbl"
    data.write_text("4|\\n")
    return adapter.open_loaded_database(SimpleNamespace(
        name="rerun", _name="rerun", scale_factor=1.0, tables={"orders": data}, output_dir=root,
        get_schema=lambda: {"orders": {"columns": [{"name": "id", "type": "INTEGER"}]}},
        get_create_tables_sql=lambda *_, **__: "CREATE TABLE orders (id INTEGER)",
    ))


def stage(adapter, root):
    session = adapter.create_connection()
    adapter.create_schema(TransactionPrimitives(scale_factor=0.01, output_dir=root / "data"), session)
    return session


def run(case):
    kind, tuning, database = case.split("-")
    root = Path(sys.argv[1]) / case
    root.mkdir(exist_ok=True)
    adapter = SparkAdapter(
        database=database, warehouse_dir=str(root / "warehouse"), master="local[1]", enable_ui=False,
        tuning_enabled=tuning == "tuned",
    )
    if tuning == "tuned":
        adapter.unified_tuning_configuration = UnifiedTuningConfiguration()
    try:
        session = {"load": load, "stage": stage}[kind](adapter, root)
    except RuntimeError as error:
        return {"error": str(error)}
    table = {"load": "orders", "stage": "benchbox_staging_manifest_v3"}[kind]
    facts = {
        "rows": [[str(value) for value in row] for row in session.table(table).collect()],
        "tables": sorted(item.name for item in session.catalog.listTables() if not item.isTemporary),
    }
    adapter.close_connection(session)
    return facts


print("FACTS", json.dumps({case: run(case) for case in sys.argv[2:]}))
"""
_LOADS = ["load-notuning-bench", "load-tuned-bench", "load-notuning-default", "load-tuned-default"]
_STAGING = "stage-notuning-bench"


def _run_in_a_new_process(root: Path, *cases: str) -> dict[str, Any]:
    pytest.importorskip("pyspark")
    done = subprocess.run(
        [sys.executable, "-c", _RUN, str(root), *cases], capture_output=True, text=True, timeout=240, check=False
    )
    assert done.returncode == 0, done.stderr[-3000:]
    return json.loads(next(line for line in done.stdout.splitlines() if line.startswith("FACTS")).removeprefix("FACTS"))


@pytest.fixture(scope="module")
def warehouses(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("warehouses")


@pytest.fixture(scope="module")
def first_process(warehouses: Path) -> dict[str, Any]:
    return _run_in_a_new_process(warehouses, *_LOADS, _STAGING)


@pytest.fixture(scope="module")
def second_process(warehouses: Path, first_process: dict[str, Any]) -> dict[str, Any]:
    return _run_in_a_new_process(warehouses, *_LOADS, _STAGING)


def _assert_loaded(facts: dict[str, Any], case: str) -> None:
    assert facts.get("rows") == [["4"]], facts
    assert DATABASE_MARKER in facts["tables"]
    assert TUNING_METADATA_TABLE in facts["tables"] or "-notuning-" in case


def test_a_first_process_fills_every_warehouse(first_process: dict[str, Any]) -> None:
    for case in _LOADS:
        _assert_loaded(first_process[case], case)
    assert first_process[_STAGING].get("rows"), first_process[_STAGING]


@pytest.mark.parametrize("case", _LOADS)
def test_a_new_process_reloads_the_warehouse_an_earlier_one_filled(second_process: dict[str, Any], case: str) -> None:
    _assert_loaded(second_process[case], case)


def test_a_new_process_replaces_the_staging_manifest_an_earlier_one_left(
    first_process: dict[str, Any], second_process: dict[str, Any]
) -> None:
    first, second = first_process[_STAGING], second_process[_STAGING]

    assert "error" not in second, second
    assert len(second["rows"]) == len(first["rows"]) > 0


def test_a_users_folder_without_the_marker_is_refused_and_kept(tmp_path: Path) -> None:
    folders = {"load-notuning-bench": "bench.db", "load-notuning-default": "."}
    kept = {case: tmp_path / case / "warehouse" / folder / "orders" / "mine.txt" for case, folder in folders.items()}
    for mine in kept.values():
        mine.parent.mkdir(parents=True)
        mine.write_text("mine", encoding="utf-8")

    facts = _run_in_a_new_process(tmp_path, *kept)

    for case, mine in kept.items():
        assert "refusing to replace table(s) orders" in facts[case].get("error", ""), facts[case]
        assert mine.read_text(encoding="utf-8") == "mine"
