from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pyarrow as pa
import pytest
from deltalake import write_deltalake
from pyiceberg.catalog.sql import SqlCatalog

from benchbox.platforms.presto import PrestoAdapter
from benchbox.platforms.trino import TrinoAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]

SERVER_COLUMNS = [("o_orderkey", "bigint"), ("o_comment", "varchar")]
STALE = pa.table({"o_comment": ["stale"], "o_orderkey": [99]})
LIVE = pa.table({"o_comment": ["", "kept"], "o_orderkey": [1, 2]})


class RecordingCursor:
    def __init__(self) -> None:
        self.rows: list[list[Any]] = []
        self.sql = ""

    def execute(self, sql: str) -> None:
        self.sql = sql
        if sql.startswith("INSERT"):
            literal = sql.split("json_parse('", 1)[1].rsplit("')", 1)[0]
            self.rows.extend(json.loads(literal.replace("''", "'")))

    def fetchall(self) -> list[Any]:
        return SERVER_COLUMNS if self.sql.startswith("DESCRIBE") else [[1]]

    def close(self) -> None:
        pass


def _delta_table(root: Path) -> Path:
    write_deltalake(str(root), STALE)
    write_deltalake(str(root), LIVE, mode="overwrite")
    return root


def _iceberg_table(root: Path) -> Path:
    catalog = SqlCatalog("test", uri=f"sqlite:///{root.parent}/catalog.db", warehouse=f"file://{root.parent}")
    catalog.create_namespace("ns")
    table = catalog.create_table("ns.orders", schema=STALE.schema, location=f"file://{root}")
    table.append(STALE)
    table.overwrite(LIVE)
    catalog.engine.dispose()
    return root


def _load(adapter_class: type, table_dir: Path) -> tuple[dict[str, int], RecordingCursor]:
    adapter = adapter_class(catalog="memory", schema="default")
    cursor = RecordingCursor()
    benchmark = SimpleNamespace(tables={"orders": [table_dir]})
    stats, _, _ = adapter.load_data(benchmark, SimpleNamespace(cursor=lambda: cursor), table_dir.parent)
    return stats, cursor


@pytest.mark.parametrize("adapter_class", [TrinoAdapter, PrestoAdapter])
@pytest.mark.parametrize("build", [_delta_table, _iceberg_table], ids=["delta", "iceberg"])
def test_table_folder_loads_its_live_rows_by_column_name(tmp_path, adapter_class, build):
    stats, cursor = _load(adapter_class, build(tmp_path / "orders"))

    assert stats == {"orders": 2}
    assert sorted(cursor.rows) == [["1", ""], ["2", "kept"]]


@pytest.mark.parametrize("adapter_class", [TrinoAdapter, PrestoAdapter])
@pytest.mark.parametrize("marker", ["_delta_log", "metadata", "nothing"])
def test_unreadable_table_folder_fails_the_load(tmp_path, adapter_class, marker):
    table_dir = tmp_path / "orders"
    (table_dir / marker).mkdir(parents=True)

    with pytest.raises(RuntimeError, match="orders"):
        _load(adapter_class, table_dir)
