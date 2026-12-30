from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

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


_WRITE_PRIMITIVES_SCHEMA = """
import sys
from pathlib import Path

from benchbox import WritePrimitives
from benchbox.platforms.spark import SparkAdapter

root = Path(sys.argv[1])
adapter = SparkAdapter(database="bench", warehouse_dir=str(root / "warehouse"), master="local[1]", enable_ui=False)
session = adapter.create_connection()
adapter.create_schema(WritePrimitives(scale_factor=0.01, output_dir=root / "data"), session)
print("MANIFEST ROWS", session.table("benchbox_staging_manifest_v3").count())
adapter.close_connection(session)
"""


def test_a_new_process_replaces_the_staging_manifest_an_earlier_one_left(tmp_path: Path) -> None:
    pytest.importorskip("pyspark")
    command = [sys.executable, "-c", _WRITE_PRIMITIVES_SCHEMA, str(tmp_path)]
    rows = []
    for _ in range(2):
        done = subprocess.run(command, capture_output=True, text=True, timeout=240, check=False)
        assert done.returncode == 0, done.stderr[-3000:]
        rows.append([line for line in done.stdout.splitlines() if line.startswith("MANIFEST ROWS")])

    assert rows[0] == rows[1] != []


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


def test_tables_without_a_format_are_not_hive_tables_unless_the_user_asks(monkeypatch: pytest.MonkeyPatch) -> None:
    setting = "spark.sql.legacy.createHiveTableByDefault"
    adapter = _adapter(monkeypatch)
    assert adapter._get_spark_conf()[setting] == "false"

    adapter.spark_config = {setting: "true"}
    assert adapter._get_spark_conf()[setting] == "true"
