from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from deltalake import write_deltalake
from pyiceberg.catalog.sql import SqlCatalog

from benchbox.core.exceptions import ConfigurationError
from benchbox.platforms import presto_trino_utils
from benchbox.platforms.presto import PrestoAdapter
from benchbox.platforms.starburst import StarburstAdapter
from benchbox.platforms.trino import TrinoAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]

SERVER_COLUMNS = [("o_orderkey", "bigint"), ("o_comment", "varchar")]
STALE = pa.table({"o_comment": ["stale"], "o_orderkey": [99]})
LIVE = pa.table({"o_comment": ["", "kept"], "o_orderkey": [1, 2]})


class RecordingCursor:
    def __init__(self, columns: list[tuple[str, str]] = SERVER_COLUMNS) -> None:
        self.columns = columns
        self.rows: list[list[Any]] = []
        self.sql = ""

    def execute(self, sql: str) -> None:
        self.sql = sql
        if sql.startswith("INSERT"):
            literal = sql.split("json_parse('", 1)[1].rsplit("')", 1)[0]
            self.rows.extend(json.loads(literal.replace("''", "'")))

    def fetchall(self) -> list[Any]:
        if self.sql.startswith("SHOW TABLES"):
            return [["orders"], ["benchbox_database_marker"]]
        return self.columns if self.sql.startswith("DESCRIBE") else [[1]]

    def close(self) -> None:
        pass


def test_delimited_insert_keeps_char_spaces_and_respects_the_null_marker(tmp_path: Path) -> None:
    path = tmp_path / "orders.tbl"
    path.write_text("1|  x|\n2| |\n3|x  |\n4|null|\n5||\n")
    cursor = RecordingCursor([("id", "bigint"), ("value", "char(4)")])
    presto_trino_utils.load_file_batches(cursor, path, "s.orders")
    assert cursor.rows == [["1", "  x"], ["2", " "], ["3", "x  "], ["4", "null"], ["5", None]]
    assert presto_trino_utils.json_cell("", "char(4)", None) == ""


def test_parquet_insert_matches_reordered_names_without_rounding_decimals(tmp_path: Path) -> None:
    path = tmp_path / "orders.parquet"
    table = pa.table(
        {"Tax": [Decimal("0.02")], "flag": ["  r "], "PRICE": [Decimal("1234567890123.45")], "status": ["o"]}
    )
    pq.write_table(table, path)
    cursor = RecordingCursor(
        [("price", "decimal(15,2)"), ("tax", "decimal(15,2)"), ("status", "char(4)"), ("flag", "char(4)")]
    )
    presto_trino_utils.load_file_batches(cursor, path, "s.orders")
    assert cursor.rows == [["1234567890123.45", "0.02", "o", "  r "]]


@pytest.mark.parametrize(
    ("names", "message"),
    [
        (["id", "other"], "is missing columns: name"),
        (["id"], "has 1 columns; target table has 2"),
        (["id", "name", "extra"], "has 3 columns; target table has 2"),
        (["id", "ID"], "has ambiguous columns: id"),
    ],
)
@pytest.mark.parametrize("values", [[1], []])
def test_parquet_insert_rejects_a_mismatched_schema(
    tmp_path: Path, names: list[str], message: str, values: list[int]
) -> None:
    path = tmp_path / "orders.parquet"
    pq.write_table(pa.table([pa.array(values, type=pa.int64())] * len(names), names=names), path)
    cursor = RecordingCursor([("id", "bigint"), ("name", "bigint")])
    with pytest.raises(ValueError, match=message):
        presto_trino_utils.load_file_batches(cursor, path, "s.orders")
    assert cursor.rows == []


def _delta_table(root: Path, stale: pa.Table = STALE, *live: pa.Table) -> Path:
    write_deltalake(str(root), stale)
    for index, data in enumerate(live or (LIVE,)):
        write_deltalake(str(root), data, mode="append" if index else "overwrite")
    return root


def _iceberg_table(root: Path, stale: pa.Table = STALE, *live: pa.Table) -> Path:
    catalog = SqlCatalog("test", uri=f"sqlite:///{root.parent}/catalog.db", warehouse=f"file://{root.parent}")
    catalog.create_namespace("ns")
    table = catalog.create_table("ns.orders", schema=stale.schema, location=f"file://{root}")
    table.append(stale)
    for index, data in enumerate(live or (LIVE,)):
        (table.append if index else table.overwrite)(data)
    catalog.engine.dispose()
    return root


def _load(
    adapter_class: type, table_dir: Path, cursor: RecordingCursor | None = None, requested_format: str | None = None
) -> tuple[dict[str, int], RecordingCursor]:
    connection = {}
    if adapter_class is StarburstAdapter:
        connection = {"host": "starburst.invalid", "username": "u@example.com/role", "password": "unused"}
    adapter = adapter_class(catalog="memory", schema="default", **connection)
    adapter.requested_table_format = requested_format
    cursor = cursor or RecordingCursor()
    benchmark = SimpleNamespace(tables={"orders": [table_dir]})
    stats, _, _ = adapter.load_data(benchmark, SimpleNamespace(cursor=lambda: cursor), table_dir.parent)
    return stats, cursor


@pytest.mark.parametrize("adapter_class", [TrinoAdapter, PrestoAdapter, StarburstAdapter])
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


class FailingCursor(RecordingCursor):
    def execute(self, sql: str) -> None:
        if sql.startswith("INSERT"):
            raise OSError("Query exceeded per-node memory limit: MEMORY_LIMIT_EXCEEDED")
        super().execute(sql)


@pytest.mark.parametrize("build_format", ["delta", "iceberg"])
@pytest.mark.parametrize(
    "columns", [SERVER_COLUMNS, [*SERVER_COLUMNS, ("o_missing", "bigint")]], ids=["insert", "column"]
)
def test_failed_table_folder_load_lets_the_process_exit(tmp_path, build_format, columns):
    table_dir = tmp_path / "orders"
    rows = 200_000
    data = pa.table({"o_orderkey": pa.array(range(rows)), "o_comment": pa.array(["x" * 20] * rows)})
    if build_format == "delta":
        write_deltalake(str(table_dir), data)
    else:
        _iceberg_table(table_dir, data, data)
    child = subprocess.run(
        [sys.executable, "-m", __name__, str(table_dir), json.dumps(columns)],
        cwd=Path(__file__).parents[3],
        env={**os.environ, "OMP_NUM_THREADS": "4"},
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert child.returncode == 1
    assert "Failed to load orders from its table folder" in child.stderr


class SlowFirstInsertCursor(RecordingCursor):
    held_bytes = 0

    def execute(self, sql: str) -> None:
        self.sql = sql
        if sql.startswith("INSERT") and not self.held_bytes:
            time.sleep(1)
            self.held_bytes = pa.total_allocated_bytes()


def test_iceberg_folder_is_read_one_data_file_at_a_time(tmp_path):
    rows = 100_000
    data = pa.table({"o_orderkey": pa.array(range(rows)), "o_comment": pa.array(["x" * 100] * rows)})
    table_dir = _iceberg_table(tmp_path / "orders", *[data] * 8)
    before = pa.total_allocated_bytes()

    _, cursor = _load(TrinoAdapter, table_dir, SlowFirstInsertCursor())

    assert cursor.held_bytes - before < 3 * data.nbytes


@pytest.mark.parametrize("build", [_delta_table, _iceberg_table], ids=["delta", "iceberg"])
def test_table_folder_values_are_not_reread_as_delimited_text(tmp_path, build):
    values = pa.table(
        {
            "o_binary": pa.array([b"", b"\x00"], pa.binary()),
            "o_char": pa.array(["", "null"]),
            "o_padded": pa.array(["  x", "NULL"]),
        }
    )
    columns = [("o_binary", "varbinary"), ("o_char", "char(4)"), ("o_padded", "char(4)")]

    _, cursor = _load(TrinoAdapter, build(tmp_path / "orders", values, values), RecordingCursor(columns))

    assert sorted(cursor.rows) == [["", "", "  x"], ["00", "null", "NULL"]]


@pytest.mark.parametrize("table_format", ["delta", "iceberg"])
def test_missing_table_folder_fails_the_load(tmp_path, table_format):
    with pytest.raises(ConfigurationError, match="'orders'.*missing or empty"):
        _load(TrinoAdapter, tmp_path / "orders", requested_format=table_format)


def test_failed_table_folder_load_reports_the_memory_limit(tmp_path, caplog):
    table_dir = _delta_table(tmp_path / "orders")

    with pytest.raises(RuntimeError, match="orders"):
        _load(PrestoAdapter, table_dir, FailingCursor())

    assert "PRESTO MEMORY LIMIT EXCEEDED" in caplog.text


if __name__ == "__main__":
    _load(TrinoAdapter, Path(sys.argv[1]), FailingCursor(json.loads(sys.argv[2])))


def test_folder_that_reports_no_size_is_kept(tmp_path, monkeypatch):
    class SizelessPath(type(tmp_path)):
        def stat(self, **kwargs: Any) -> os.stat_result:
            return os.stat_result((*super().stat(**kwargs)[:6], 0, 0, 0, 0))

    monkeypatch.setattr(presto_trino_utils, "Path", SizelessPath)
    folder, empty = tmp_path / "orders", tmp_path / "orders.tbl"
    folder.mkdir()
    empty.touch()

    assert presto_trino_utils.normalize_existing_files([folder, empty]) == [folder]
