import json
import sys
from pathlib import Path

import pytest

from benchbox.core.datavault.etl.transformer import DataVaultETLTransformer
from benchbox.core.primitives.generator_base import PrimitivesDataGeneratorBase
from benchbox.core.read_primitives.benchmark import ReadPrimitivesBenchmark
from benchbox.core.tpch.schema import TABLES_BY_NAME

duckdb = pytest.importorskip("duckdb")

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


class _Generator(PrimitivesDataGeneratorBase):
    _benchmark_name = "test_primitives"
    _display_name = "Test Primitives"
    _auxiliary_dir = "test_primitives_auxiliary"
    _logger_name = "benchbox.core.test_primitives.generator"


def _value(column, row: int):
    sql_type = column.get_sql_type()
    if sql_type == "INTEGER":
        return row if column.name in {"o_orderkey", "l_orderkey", "l_linenumber"} else 1
    if sql_type.startswith("DECIMAL"):
        return str(row) if column.name == "l_quantity" else f"{row}.50"
    if sql_type == "DATE":
        return "1995-01-01"
    if column.name == "l_shipmode":
        return ["REG AIR", "MAIL", "SHIP"][row % 3]
    if column.name in {"o_orderstatus", "l_linestatus", "l_returnflag"}:
        return "OF"[row % 2]
    return f"{column.name[:1]}{row}"


def _write_table(directory: Path, table_name: str, *, partition_by: str | None = None, rows: int = 4) -> list[Path]:
    columns = TABLES_BY_NAME[table_name].columns
    connection = duckdb.connect()
    declared = ", ".join(f"{c.name} {c.get_sql_type()}" for c in columns)
    connection.execute(f"CREATE TABLE source ({declared})")
    connection.executemany(
        f"INSERT INTO source VALUES ({', '.join('?' for _ in columns)})",
        [[_value(c, row) for c in columns] for row in range(1, rows + 1)],
    )
    if partition_by is None:
        path = directory / f"{table_name}.parquet"
        connection.execute(f"COPY source TO '{path}' (FORMAT PARQUET)")
        paths = [path]
    else:
        root = directory / table_name
        connection.execute(f"COPY source TO '{root}' (FORMAT PARQUET, PARTITION_BY ({partition_by}))")
        paths = sorted(root.rglob("*.parquet"))
    connection.close()
    return paths


def _write_manifest(directory: Path, tables: dict[str, list[Path]]) -> None:
    manifest = {
        "version": 2,
        "tables": {
            name: {"formats": {"parquet": [{"path": str(path.relative_to(directory))} for path in paths]}}
            for name, paths in tables.items()
        },
    }
    (directory / "_datagen_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


@pytest.mark.parametrize("with_duckdb", [True, False])
def test_staging_from_hive_lineitem_matches_unpartitioned(tmp_path, monkeypatch, with_duckdb):
    flat_dir = tmp_path / "flat"
    hive_dir = tmp_path / "hive"
    flat_dir.mkdir()
    hive_dir.mkdir()
    flat = _write_table(flat_dir, "lineitem", rows=7)
    hive = _write_table(hive_dir, "lineitem", partition_by="l_shipmode", rows=7)
    assert len(hive) > 1
    if not with_duckdb:
        monkeypatch.setitem(sys.modules, "duckdb", None)

    staged = []
    for name, paths in (("flat", flat), ("hive", hive)):
        generator = _Generator(scale_factor=0.01, output_dir=tmp_path / f"out_{name}", quiet=True)
        generator.output_dir.mkdir()
        output = generator._write_staging_file_from_arrow_source("lineitem_stage.tbl", "lineitem", "parquet", paths)
        staged.append(Path(str(output)).read_bytes())

    assert staged[0].count(b"\n") == 7
    assert staged[1] == staged[0]


def test_data_vault_transform_reads_hive_partitioned_orders(tmp_path):
    source = tmp_path / "tpch"
    source.mkdir()
    tables = {
        name: _write_table(source, name, partition_by="o_orderstatus" if name == "orders" else None, rows=2)
        for name in TABLES_BY_NAME
    }
    _write_manifest(source, tables)

    outputs = DataVaultETLTransformer(scale_factor=0.01).transform(tpch_dir=source, output_dir=tmp_path / "out")

    satellite = Path(outputs["sat_order"]).read_text(encoding="utf-8")
    assert satellite.count("\n") == 2
    assert "|F|1.50|1995-01-01|" in satellite
    assert "|O|2.50|1995-01-01|" in satellite


def test_read_primitives_loads_hive_partitioned_orders(tmp_path):
    paths = _write_table(tmp_path, "orders", partition_by="o_orderstatus")
    benchmark = ReadPrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path, quiet=True)
    benchmark.tables = {"orders": paths}
    connection = duckdb.connect()

    benchmark._load_data(connection)

    loaded = connection.execute(
        "SELECT o_orderkey, o_orderstatus, o_totalprice, o_comment FROM orders ORDER BY o_orderkey"
    ).fetchall()
    assert [(key, status, float(price), comment) for key, status, price, comment in loaded] == [
        (1, "F", 1.5, "o1"),
        (2, "O", 2.5, "o2"),
        (3, "F", 3.5, "o3"),
        (4, "O", 4.5, "o4"),
    ]
