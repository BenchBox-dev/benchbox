from __future__ import annotations

import threading

import pyarrow as pa
import pytest

pl = pytest.importorskip("polars")
pytest.importorskip("deltalake")
pytest.importorskip("duckdb")

from benchbox.core.tpcdi.dataframe.common import empty_table
from benchbox.core.tpcdi.dataframe.delta_warehouse import DELTA_TABLES, DeltaWarehouse
from benchbox.core.tpcdi.dataframe.export_session import DuckDBExportSession

pytestmark = [
    pytest.mark.integration,
    pytest.mark.slow,
    pytest.mark.tpcdi,
]

TABLE = "FactCashBalances"


def rows(count: int) -> pa.Table:
    ids = pl.int_range(0, count, eager=True, dtype=pl.Int32)
    return (
        pl.DataFrame({"SK_CustomerID": ids, "SK_AccountID": ids, "SK_DateID": ids, "Cash": ids, "BatchID": ids})
        .to_arrow()
        .cast(empty_table(TABLE).schema)
    )


def test_a_reader_sees_only_committed_versions_while_a_write_is_in_progress(tmp_path):
    root = tmp_path / "delta"
    warehouse = DeltaWarehouse(root)
    warehouse.initialize({name: empty_table(name) for name in DELTA_TABLES})
    first, second = 1_000, 6_000_000
    warehouse.write(TABLE, rows(first))
    session = DuckDBExportSession(warehouse)
    writer = threading.Thread(target=warehouse.write, args=(TABLE, rows(second)))
    seen = []
    try:
        reader = session.visibility_session()
        writer.start()
        while writer.is_alive():
            seen.append(reader.execute(f"SELECT count(*) FROM {TABLE}").fetchone()[0])
        writer.join()
        seen.append(reader.execute(f"SELECT count(*) FROM {TABLE}").fetchone()[0])
    finally:
        if writer.is_alive():
            writer.join()
        session.close()

    assert set(seen) <= {first, second}
    assert seen[-1] == second
