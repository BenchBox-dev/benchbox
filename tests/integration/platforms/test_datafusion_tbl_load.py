# Copyright 2026 Joe Harris / BenchBox Project

# TPC Benchmark(TM) H (TPC-H) - Copyright (C) Transaction Processing Performance Council.
# This implementation is derived from TPC-H.

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

from pathlib import Path

import pytest

from benchbox.utils.file_format import TRAILING_DUMMY_COLUMN

pytestmark = [
    pytest.mark.integration,
    pytest.mark.slow,
]

_TPCH_TABLES = ("lineitem", "orders", "partsupp", "part", "customer", "supplier", "nation", "region")
_LINEITEM_COLUMN_COUNT = 16


@pytest.fixture(scope="module")
def tpch_tbl_dir(tmp_path_factory):
    from benchbox.core.tpch.generator import TPCHDataGenerator

    output_dir = tmp_path_factory.mktemp("datafusion_tbl_load")
    generated = TPCHDataGenerator(scale_factor=0.01, output_dir=output_dir).generate()
    return next(Path(paths[0] if isinstance(paths, list) else paths).parent for paths in generated.values())


@pytest.mark.parametrize("table_mode", ["native", "external"])
def test_datafusion_loads_trailing_delimiter_tbl(tpch_tbl_dir, tmp_path, table_mode):
    pytest.importorskip("datafusion", reason="DataFusion not installed")

    from benchbox import TPCH
    from benchbox.platforms.datafusion import DataFusionAdapter

    benchmark = TPCH(scale_factor=0.01)
    adapter = DataFusionAdapter(working_dir=str(tmp_path / f"wd_{table_mode}"))
    adapter.table_mode = table_mode
    connection = adapter.create_connection()
    adapter.create_schema(benchmark, connection)

    table_stats, _, _ = adapter.load_data(benchmark, connection, tpch_tbl_dir)

    for table in _TPCH_TABLES:
        assert table_stats.get(table, 0) > 0, f"{table} loaded 0 rows under {table_mode}: {table_stats}"

    columns = [
        row[0]
        for row in connection.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'lineitem'"
        ).fetchall()
    ]
    assert TRAILING_DUMMY_COLUMN not in columns, f"dummy column leaked under {table_mode}: {columns}"
    assert len(columns) == _LINEITEM_COLUMN_COUNT, f"unexpected lineitem schema under {table_mode}: {columns}"

    queried = connection.execute("SELECT COUNT(*) FROM lineitem").fetchall()[0][0]
    assert queried == table_stats["lineitem"]


def test_datafusion_external_mode_answers_tpch_from_the_text_files(tpch_tbl_dir, tmp_path):
    pytest.importorskip("datafusion", reason="DataFusion not installed")

    from benchbox import TPCH
    from benchbox.platforms.datafusion import DataFusionAdapter

    benchmark = TPCH(scale_factor=0.01, output_dir=tpch_tbl_dir)
    benchmark.generate_data()
    queries = benchmark.get_queries(dialect="datafusion")
    answers = {}
    plans = {}
    for table_mode in ("native", "external"):
        adapter = DataFusionAdapter(working_dir=str(tmp_path / table_mode))
        adapter.table_mode = table_mode
        connection = adapter.create_connection()
        if table_mode == "native":
            adapter.create_schema(benchmark, connection)
        adapter.load_data(benchmark, connection, tpch_tbl_dir)
        answers[table_mode] = {
            query_id: connection.sql(query).to_arrow_table().to_pylist() for query_id, query in queries.items()
        }
        plans[table_mode] = (
            connection.sql("EXPLAIN SELECT l_orderkey FROM lineitem").collect()[0].to_pydict()["plan"][1]
        )

    assert len(answers["external"]) == 22
    assert answers["external"] == answers["native"]
    assert "file_type=csv" in plans["external"]
    assert not list((tmp_path / "external").rglob("*.parquet"))
