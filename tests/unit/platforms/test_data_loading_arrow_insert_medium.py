from __future__ import annotations

import hashlib
from datetime import date
from decimal import Decimal

import pytest

duckdb = pytest.importorskip("duckdb")
pa = pytest.importorskip("pyarrow")

from benchbox.platforms.base.data_loading import (
    insert_arrow_table,
)

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]

DDL = "CREATE TABLE t (id INTEGER, name VARCHAR, d DATE, amt DECIMAL(12,2), note VARCHAR)"
COLUMNS = ["id", "name", "d", "amt", "note"]


def _arrow_table(rows: int = 2500) -> pa.Table:
    return pa.table(
        {
            "id": pa.array(range(rows), type=pa.int32()),
            "name": pa.array([None if i % 7 == 0 else f"name-{i}" for i in range(rows)], type=pa.string()),
            "d": pa.array([None if i % 11 == 0 else date(2020, 1, 1 + i % 28) for i in range(rows)], type=pa.date32()),
            "amt": pa.array(
                [None if i % 5 == 0 else Decimal(i) / Decimal(100) for i in range(rows)], type=pa.decimal128(12, 2)
            ),
            "note": pa.array([None] * rows, type=pa.string()),
        }
    )


def _digests(conn) -> dict[str, str]:
    result = {"count": str(conn.execute("SELECT COUNT(*) FROM t").fetchone()[0])}
    for col in COLUMNS:
        values = conn.execute(f"SELECT CAST({col} AS VARCHAR) FROM t ORDER BY id").fetchall()
        result[col] = hashlib.sha256(repr(values).encode()).hexdigest()
    return result


def _legacy_load(conn, table: pa.Table) -> None:
    names = table.schema.names
    sql = f"INSERT INTO t ({','.join(names)}) VALUES ({','.join('?' for _ in names)})"
    rows = [tuple(row[c] for c in names) for row in table.to_pylist()]
    for i in range(0, len(rows), 1000):
        conn.executemany(sql, rows[i : i + 1000])


def test_insert_arrow_table_matches_legacy_executemany_digests():
    table = _arrow_table()
    old = duckdb.connect(":memory:")
    new = duckdb.connect(":memory:")
    old.execute(DDL)
    new.execute(DDL)

    _legacy_load(old, table)
    assert insert_arrow_table(new, "t", table) == table.num_rows

    assert _digests(new) == _digests(old)
    assert _digests(new)["count"] == str(table.num_rows)
