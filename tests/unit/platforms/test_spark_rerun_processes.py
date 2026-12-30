from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from benchbox.core.tuning.metadata import TuningMetadataManager
from benchbox.platforms.base.connection_lifecycle import DATABASE_MARKER, TUNING_METADATA_TABLE
from benchbox.platforms.spark import SparkAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]

_LOAD = """
import sys
from pathlib import Path
from types import SimpleNamespace

from benchbox.core.tuning.interface import UnifiedTuningConfiguration
from benchbox.platforms.spark import SparkAdapter

root, tuned, database = Path(sys.argv[1]), sys.argv[2] == "tuned", sys.argv[3]
data = root / "orders.tbl"
data.write_text("4|\\n")
benchmark = SimpleNamespace(
    name="rerun", _name="rerun", scale_factor=1.0, tables={"orders": data}, output_dir=root,
    get_schema=lambda: {"orders": {"columns": [{"name": "id", "type": "INTEGER"}]}},
    get_create_tables_sql=lambda *_, **__: "CREATE TABLE orders (id INTEGER)",
)
adapter = SparkAdapter(
    database=database, warehouse_dir=str(root / "warehouse"), master="local[1]", enable_ui=False, tuning_enabled=tuned
)
if tuned:
    adapter.unified_tuning_configuration = UnifiedTuningConfiguration()
session = adapter.open_loaded_database(benchmark)
print("ROWS", [row[0] for row in session.sql("SELECT id FROM orders").collect()])
print("TABLES", sorted(table.name for table in session.catalog.listTables() if not table.isTemporary))
adapter.close_connection(session)
"""


def _load_in_a_new_process(root: Path, tuning: str, database: str) -> subprocess.CompletedProcess[str]:
    pytest.importorskip("pyspark")
    return subprocess.run(
        [sys.executable, "-c", _LOAD, str(root), tuning, database],
        capture_output=True,
        text=True,
        timeout=240,
        check=False,
    )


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


_CREATE = ["CREATE TABLE orders (id INT) USING PARQUET", "CREATE TABLE lineitem (id INT) USING PARQUET"]


@pytest.mark.parametrize(("marked", "force"), [(True, False), (False, True)], ids=["marked", "forced"])
def test_leftover_folders_are_cleared_before_any_table_is_created(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, marked: bool, force: bool
) -> None:
    database = _leftover_warehouse(tmp_path, marked=marked)

    _adapter(monkeypatch, force=force)._clear_own_orphaned_tables(_session(tmp_path, set()), _CREATE)

    assert not (database / "orders").exists()


def test_a_table_spark_knows_keeps_its_folder_even_beside_a_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = _leftover_warehouse(tmp_path, marked=True)

    _adapter(monkeypatch)._clear_own_orphaned_tables(_session(tmp_path, {"orders"}), _CREATE)

    assert (database / "orders" / "part-0.parquet").exists()


def test_a_leftover_folder_that_cannot_be_removed_stops_the_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _leftover_warehouse(tmp_path, marked=True)

    def fail(path: Path) -> None:
        raise PermissionError(path)

    monkeypatch.setattr("benchbox.platforms.spark.shutil.rmtree", fail)

    with pytest.raises(RuntimeError, match=r"Could not remove the files an earlier run left in .*orders"):
        _adapter(monkeypatch)._clear_own_orphaned_tables(_session(tmp_path, set()), _CREATE)


@pytest.mark.parametrize(
    ("tuning", "database"), [("notuning", "bench"), ("tuned", "bench"), ("notuning", "default"), ("tuned", "default")]
)
def test_a_new_process_reloads_the_warehouse_an_earlier_one_filled(tmp_path: Path, tuning: str, database: str) -> None:
    for _ in range(2):
        done = _load_in_a_new_process(tmp_path, tuning, database)

        assert done.returncode == 0, done.stderr[-3000:]
        assert "ROWS [4]" in done.stdout
        assert DATABASE_MARKER in done.stdout
        assert (TUNING_METADATA_TABLE in done.stdout) or tuning == "notuning"


@pytest.mark.parametrize(("database", "folder"), [("bench", "bench.db"), ("default", ".")])
def test_a_users_folder_without_the_marker_is_refused_and_kept(tmp_path: Path, database: str, folder: str) -> None:
    mine = tmp_path / "warehouse" / folder / "orders" / "mine.txt"
    mine.parent.mkdir(parents=True)
    mine.write_text("mine", encoding="utf-8")

    done = _load_in_a_new_process(tmp_path, "notuning", database)

    assert done.returncode != 0
    assert "refusing to replace table(s) orders" in done.stderr
    assert mine.read_text(encoding="utf-8") == "mine"


def test_bookkeeping_tables_name_a_format_so_spark_never_makes_hive_tables() -> None:
    manager = TuningMetadataManager(object.__new__(SparkAdapter))

    assert manager._get_create_table_sql().rstrip().endswith("USING PARQUET")
    assert manager._get_create_table_sql(DATABASE_MARKER, "table_name VARCHAR(255)").rstrip().endswith("USING PARQUET")
