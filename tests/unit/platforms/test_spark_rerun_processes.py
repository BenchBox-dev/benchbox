from __future__ import annotations

import subprocess
import sys
from pathlib import Path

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

root, tuned = Path(sys.argv[1]), sys.argv[2] == "tuned"
data = root / "orders.tbl"
data.write_text("4|\\n")
benchmark = SimpleNamespace(
    name="rerun", _name="rerun", scale_factor=1.0, tables={"orders": data}, output_dir=root,
    get_schema=lambda: {"orders": {"columns": [{"name": "id", "type": "INTEGER"}]}},
    get_create_tables_sql=lambda *_, **__: "CREATE TABLE orders (id INTEGER)",
)
adapter = SparkAdapter(
    database="bench", warehouse_dir=str(root / "warehouse"), master="local[1]", enable_ui=False, tuning_enabled=tuned
)
if tuned:
    adapter.unified_tuning_configuration = UnifiedTuningConfiguration()
session = adapter.open_loaded_database(benchmark)
print("ROWS", [row[0] for row in session.sql("SELECT id FROM orders").collect()])
print("TABLES", sorted(table.name for table in session.catalog.listTables() if not table.isTemporary))
adapter.close_connection(session)
"""


def _load_in_a_new_process(root: Path, tuning: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", _LOAD, str(root), tuning], capture_output=True, text=True, timeout=240, check=False
    )


@pytest.mark.parametrize("tuning", ["notuning", "tuned"])
def test_a_new_process_reloads_the_warehouse_an_earlier_one_filled(tmp_path: Path, tuning: str) -> None:
    for _ in range(2):
        done = _load_in_a_new_process(tmp_path, tuning)

        assert done.returncode == 0, done.stderr[-3000:]
        assert "ROWS [4]" in done.stdout
        assert DATABASE_MARKER in done.stdout
        assert (TUNING_METADATA_TABLE in done.stdout) or tuning == "notuning"


def test_a_users_folder_without_the_marker_is_refused_and_kept(tmp_path: Path) -> None:
    mine = tmp_path / "warehouse" / "bench.db" / "orders" / "mine.txt"
    mine.parent.mkdir(parents=True)
    mine.write_text("mine", encoding="utf-8")

    done = _load_in_a_new_process(tmp_path, "notuning")

    assert done.returncode != 0
    assert "refusing to replace table(s) orders" in done.stderr
    assert mine.read_text(encoding="utf-8") == "mine"


def test_bookkeeping_tables_name_a_format_so_spark_never_makes_hive_tables() -> None:
    manager = TuningMetadataManager(object.__new__(SparkAdapter))

    assert manager._get_create_table_sql().rstrip().endswith("USING PARQUET")
    assert manager._get_create_table_sql(DATABASE_MARKER, "table_name VARCHAR(255)").rstrip().endswith("USING PARQUET")
