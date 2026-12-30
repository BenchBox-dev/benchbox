from __future__ import annotations

from decimal import Decimal

import pytest

from benchbox.core.transaction_primitives.benchmark import TransactionPrimitivesBenchmark
from benchbox.core.write_primitives.benchmark import WritePrimitivesBenchmark

pa = pytest.importorskip("pyarrow")
pytest.importorskip("deltalake")

pytestmark = [pytest.mark.unit, pytest.mark.medium]


def test_dataframe_orders_table_stores_totalprice_as_decimal(tmp_path):
    from deltalake import DeltaTable
    from deltalake.writer import write_deltalake

    benchmark = TransactionPrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path)
    table_path = tmp_path / "orders"
    benchmark._setup_transaction_table(spark_session=None, table_path=table_path)
    inserted = benchmark._create_test_orders_df(None, start_key=8_000_001, count=3)
    write_deltalake(str(table_path), pa.Table.from_pandas(inserted), mode="append")

    table = DeltaTable(str(table_path)).to_pyarrow_table()

    assert table.schema.field("o_totalprice").type == pa.decimal128(15, 2)
    assert pa.compute.sum(table["o_totalprice"]).as_py() == Decimal("155006.50")


def test_aggregate_state_source_keeps_lineitem_amounts_decimal(tmp_path):
    import pyarrow.parquet as pq

    row = "1|2|3|1|17.00|90071992547.93|0.10|0.00|N|O|1996-03-13|1996-03-13|1996-03-13|x|x|x|\n"
    source = tmp_path / "lineitem.tbl"
    source.write_text(row, encoding="utf-8")

    WritePrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path)._write_aggregate_parquet(
        "lineitem", "tbl", [source], tmp_path / "cache"
    )
    table = pq.read_table(tmp_path / "cache" / "data.parquet")

    assert table.schema.field("l_extendedprice").type == pa.decimal128(15, 2)
    assert table["l_extendedprice"][0].as_py() == Decimal("90071992547.93")
