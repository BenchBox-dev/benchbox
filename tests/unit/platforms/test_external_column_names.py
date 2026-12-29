from __future__ import annotations

from types import SimpleNamespace

import duckdb
import pytest

from benchbox.core.benchmark_registry import get_benchmark_class, list_benchmark_ids
from benchbox.platforms.base.external_scan import get_benchmark_column_names
from benchbox.platforms.duckdb import DuckDBAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]


@pytest.mark.parametrize("benchmark_id", list_benchmark_ids())
def test_every_benchmark_schema_shape_resolves_its_columns(benchmark_id, tmp_path):
    benchmark = get_benchmark_class(benchmark_id)(scale_factor=1.0, output_dir=tmp_path)
    ddl = benchmark.get_create_tables_sql(dialect="duckdb")
    declared = {name.lower() for name in getattr(benchmark, "_impl", benchmark).get_schema()}

    with duckdb.connect() as connection:
        connection.execute(ddl)
        created = connection.execute("SELECT table_name FROM duckdb_tables()").fetchall()
        tables = [name for (name,) in created if name.lower() in declared]
        assert tables
        for table in tables:
            expected = [row[1] for row in connection.execute(f"PRAGMA table_info('{table}')").fetchall()]
            resolved = get_benchmark_column_names(benchmark, table)
            assert resolved is not None, table
            assert [name.lower() for name in resolved] == [name.lower() for name in expected], table


def test_tsbs_external_views_load_every_row(tmp_path):
    benchmark = get_benchmark_class("tsbs_devops")(scale_factor=0.01, output_dir=tmp_path)
    columns = list(benchmark.get_schema()["tags"]["columns"])
    path = tmp_path / "tags.csv"
    path.write_text(
        ",".join(columns) + "\n" + "".join(",".join(["1"] * len(columns)) + "\n" for _ in range(3)),
        encoding="utf-8",
    )
    source = SimpleNamespace(tables={"tags": path}, get_schema=benchmark.get_schema, csv_has_header=True)

    with duckdb.connect() as connection:
        rows, _, _ = DuckDBAdapter().create_external_tables(source, connection, tmp_path)
        names = [row[0] for row in connection.execute("DESCRIBE tags").fetchall()]

    assert rows == {"tags": 3}
    assert names == columns
