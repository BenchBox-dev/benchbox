from __future__ import annotations

import json
from decimal import Decimal

import pytest

from benchbox.core.datavault.etl.transformer import DataVaultETLTransformer
from benchbox.utils.datagen_version import manifest_datagen_is_current

duckdb = pytest.importorskip("duckdb")

pytestmark = [pytest.mark.unit, pytest.mark.medium]

PRICES = ("0.10", "0.20", "2.30")
COLUMNS = DataVaultETLTransformer.TPCH_COLUMNS["lineitem"]


def _row(number, price):
    values = dict.fromkeys(COLUMNS, "x")
    values.update(
        l_orderkey=str(number),
        l_partkey="1",
        l_suppkey="1",
        l_linenumber="1",
        l_quantity="17",
        l_extendedprice=price,
        l_discount="0.10",
        l_tax="0.00",
        l_shipdate="1996-03-13",
        l_commitdate="1996-03-13",
        l_receiptdate="1996-03-13",
    )
    return "|".join(values[name] for name in COLUMNS) + "|\n"


def _write_source(directory, fmt):
    directory.mkdir()
    text = "".join(_row(number, price) for number, price in enumerate(PRICES))
    (directory / "lineitem.tbl").write_text(text, encoding="utf-8")
    if fmt == "parquet":
        prices = "CASE l_orderkey " + " ".join(f"WHEN {n} THEN {p}" for n, p in enumerate(PRICES)) + " END"
        duckdb.connect().execute(
            f"COPY (SELECT l_orderkey, l_partkey, l_suppkey, l_linenumber, CAST(17 AS DECIMAL(15,2)) AS l_quantity, "
            f"CAST({prices} AS DECIMAL(15,2)) AS l_extendedprice, CAST(0.10 AS DECIMAL(15,2)) AS l_discount "
            f"FROM range(3) AS r(l_orderkey), (SELECT 1 AS l_partkey, 1 AS l_suppkey, 1 AS l_linenumber)) "
            f"TO '{directory / 'lineitem.parquet'}' (FORMAT PARQUET)"
        )
        (directory / "lineitem.tbl").unlink()
    return directory


@pytest.mark.parametrize("fmt", ["tbl", "parquet"])
def test_vault_source_amounts_stay_decimal(tmp_path, fmt):
    source = _write_source(tmp_path / "tpch", fmt)
    connection = duckdb.connect()
    transformer = DataVaultETLTransformer(scale_factor=0.01)

    transformer._load_tpch_tables(connection, source, tables=["sat_lineitem"])
    result = connection.execute(
        "SELECT SUM(l_extendedprice), typeof(SUM(l_extendedprice)), "
        "SUM(l_extendedprice * l_discount), typeof(l_quantity) FROM lineitem GROUP BY typeof(l_quantity)"
    ).fetchone()

    assert result == (Decimal("2.60"), "DECIMAL(38,2)", Decimal("0.2600"), "BIGINT")


def test_vault_text_output_writes_amounts_with_cents(tmp_path):
    source = _write_source(tmp_path / "tpch", "tbl")
    output = tmp_path / "vault"

    paths = DataVaultETLTransformer(scale_factor=0.01).transform(source, output, tables=["sat_lineitem"])

    written = paths["sat_lineitem"].read_text(encoding="utf-8")
    assert "|0.10|0.10|" in written and "|2.30|0.10|" in written


def test_vault_written_with_floating_point_amounts_is_regenerated(tmp_path):
    source = _write_source(tmp_path / "tpch", "tbl")
    output = tmp_path / "vault"
    DataVaultETLTransformer(scale_factor=0.01).transform(source, output, tables=["sat_lineitem"])
    manifest = json.loads((output / "_datagen_manifest.json").read_text(encoding="utf-8"))

    assert manifest_datagen_is_current(manifest, benchmark="datavault")
    assert not manifest_datagen_is_current({**manifest, "benchmark_datagen_version": 1}, benchmark="datavault")
