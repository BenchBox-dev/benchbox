from __future__ import annotations

import hashlib

import pytest

duckdb = pytest.importorskip("duckdb")
pa = pytest.importorskip("pyarrow")

from benchbox.platforms.base.data_loading import (
    insert_arrow_table,
)
from tests.unit.platforms.test_data_loading_arrow_insert import COLUMNS, DDL, _arrow_table

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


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
