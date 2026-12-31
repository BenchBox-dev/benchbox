from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from benchbox.platforms.base.connection_lifecycle import DATABASE_MARKER, TUNING_METADATA_TABLE
from benchbox.platforms.spark import SparkAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]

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


def _leftover_warehouse(root: Path, *, marked: bool) -> Path:
    database = root / "bench.db"
    for name in ("orders", *([DATABASE_MARKER] if marked else [])):
        (database / name).mkdir(parents=True)
        (database / name / "part-0.parquet").write_text(name, encoding="utf-8")
    return database


def _session(root: Path, known: set[str]) -> Any:
    return SimpleNamespace(
        conf=SimpleNamespace(get=lambda *_: str(root)),
        catalog=SimpleNamespace(currentDatabase=lambda: "bench", tableExists=lambda name: name.strip("`") in known),
    )


def _adapter(monkeypatch: pytest.MonkeyPatch, *, force: bool = False) -> SparkAdapter:
    monkeypatch.setattr("benchbox.platforms.spark.check_platform_dependencies", lambda *_, **__: (True, []))
    return SparkAdapter(database="bench", force_recreate=force)


_CREATED = ["`orders`", "lineitem"]


@pytest.mark.parametrize(("marked", "force"), [(True, False), (False, True)], ids=["marked", "forced"])
def test_leftover_folders_are_cleared_before_any_table_is_created(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, marked: bool, force: bool
) -> None:
    database = _leftover_warehouse(tmp_path, marked=marked)

    _adapter(monkeypatch, force=force)._clear_own_orphaned_tables(_session(tmp_path, set()), _CREATED)

    assert not (database / "orders").exists()


def test_a_table_spark_knows_keeps_its_folder_even_beside_a_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = _leftover_warehouse(tmp_path, marked=True)

    _adapter(monkeypatch)._clear_own_orphaned_tables(_session(tmp_path, {"orders"}), _CREATED)

    assert (database / "orders" / "part-0.parquet").exists()


@pytest.mark.parametrize(
    ("case_sensitive", "folder"), [("false", "benchdb.db/dimaccount"), ("true", "BenchDb.db/DimAccount")]
)
def test_a_mixed_case_table_is_looked_up_in_the_folder_spark_uses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case_sensitive: str, folder: str
) -> None:
    (tmp_path / folder).mkdir(parents=True)
    session = _session(tmp_path, set())
    session.catalog.currentDatabase = lambda: "BenchDb"
    settings = {"spark.sql.warehouse.dir": str(tmp_path), "spark.sql.caseSensitive": case_sensitive}
    session.conf.get = settings.get

    found = _adapter(monkeypatch)._warehouse_table_dir(session, "`DimAccount`")

    assert found == (tmp_path / folder).resolve()


def test_a_refused_load_keeps_the_tuning_records_it_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    database = _leftover_warehouse(tmp_path, marked=False)
    record = database / TUNING_METADATA_TABLE / "part-0.parquet"
    record.parent.mkdir()
    record.write_text("record", encoding="utf-8")

    with pytest.raises(RuntimeError, match="refusing to replace table"):
        _adapter(monkeypatch)._drop_leftover_records(_session(tmp_path, set()))

    assert record.read_text(encoding="utf-8") == "record"


def test_a_leftover_folder_that_cannot_be_removed_stops_the_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _leftover_warehouse(tmp_path, marked=True)

    def fail(path: Path) -> None:
        raise PermissionError(path)

    monkeypatch.setattr("benchbox.platforms.spark.shutil", SimpleNamespace(rmtree=fail))

    with pytest.raises(RuntimeError, match=r"Could not remove the files an earlier run left in .*orders"):
        _adapter(monkeypatch)._clear_own_orphaned_tables(_session(tmp_path, set()), _CREATED)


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


def test_tables_without_a_format_are_not_hive_tables_unless_the_user_asks(monkeypatch: pytest.MonkeyPatch) -> None:
    setting = "spark.sql.legacy.createHiveTableByDefault"
    adapter = _adapter(monkeypatch)
    assert adapter._get_spark_conf()[setting] == "false"

    adapter.spark_config = {setting: "true"}
    assert adapter._get_spark_conf()[setting] == "true"
