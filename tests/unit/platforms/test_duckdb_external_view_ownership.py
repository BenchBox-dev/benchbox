from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from benchbox.platforms.duckdb import DuckDBAdapter
from benchbox.platforms.hardcharger import HardchargerAdapter
from benchbox.platforms.motherduck import MotherDuckAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]


def source_at(folder: Path, value: int, suffix: str = "parquet") -> SimpleNamespace:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"nation.{suffix}"
    if suffix == "parquet":
        pq.write_table(pa.table({"n_nationkey": [value]}), path)
    else:
        path.write_text(f"{value}|\n" if suffix == "tbl" else f"{value}\n", encoding="utf-8")
    return SimpleNamespace(
        tables={"nation": path},
        get_schema=lambda: {"nation": {"columns": [{"name": "n_nationkey", "type": "INTEGER"}]}},
    )


def adapters() -> list:
    return [
        DuckDBAdapter(),
        MotherDuckAdapter(token="unused"),
        HardchargerAdapter(dry_run=True),
    ]


@pytest.fixture(params=range(3), ids=["duckdb", "motherduck", "hardcharger"])
def adapter(request):
    return adapters()[request.param]


def register(adapter, connection, benchmark, folder: Path) -> None:
    adapter.create_external_tables(benchmark, connection, folder)


def definition(connection) -> str:
    return connection.execute("SELECT sql FROM duckdb_views() WHERE view_name = 'nation'").fetchone()[0]


def values(connection) -> list[int]:
    return [row[0] for row in connection.execute("SELECT n_nationkey FROM nation").fetchall()]


@pytest.mark.parametrize(
    "body",
    [
        "SELECT 1 AS n_nationkey",
        "SELECT * FROM mine",
        "SELECT * FROM read_parquet('{path}')",
        "SELECT * FROM read_parquet('{path}', hive_partitioning=false) WHERE n_nationkey > 0",
        "SELECT n_nationkey + 1 AS n_nationkey FROM read_parquet('{path}', hive_partitioning=false)",
        "SELECT n_nationkey FROM read_parquet('{path}', hive_partitioning=false)",
        "SELECT DISTINCT * FROM read_parquet('{path}', hive_partitioning=false)",
        "SELECT * FROM read_parquet('{path}', hive_partitioning=false) LIMIT 1",
        "SELECT * FROM read_parquet('{path}', hive_partitioning=false) JOIN mine USING (n_nationkey)",
        "SELECT * FROM (SELECT * FROM read_parquet('{path}', hive_partitioning=false) WHERE n_nationkey > 0)",
        "SELECT * FROM read_parquet('{path}', hive_partitioning=false) UNION ALL SELECT * FROM mine",
        "SELECT * FROM benchbox_lake_mine.nation",
    ],
)
def test_a_view_benchbox_did_not_write_is_kept_and_named(adapter, body, tmp_path):
    benchmark = source_at(tmp_path / "data", 1)
    with duckdb.connect() as connection:
        connection.execute("CREATE TABLE mine AS SELECT 7 AS n_nationkey")
        connection.execute("ATTACH ':memory:' AS benchbox_lake_mine")
        connection.execute("CREATE TABLE benchbox_lake_mine.nation AS SELECT 7 AS n_nationkey")
        connection.execute(f"CREATE VIEW nation AS {body.format(path=benchmark.tables['nation'])}")
        before = definition(connection)

        with pytest.raises(RuntimeError, match="nation"):
            register(adapter, connection, benchmark, tmp_path / "data")

        assert definition(connection) == before


@pytest.mark.parametrize("suffix", ["parquet", "tbl", "csv"])
@pytest.mark.parametrize("folder", ["data", "it's[1]"])
def test_a_benchbox_view_is_replaced_from_the_same_or_another_folder(adapter, suffix, folder, tmp_path):
    first = source_at(tmp_path / folder, 1, suffix)
    with duckdb.connect() as connection:
        register(adapter, connection, first, tmp_path / folder)
        register(adapter, connection, first, tmp_path / folder)
        assert values(connection) == [1]

        register(adapter, connection, source_at(tmp_path / "other", 2, suffix), tmp_path / "other")

        assert values(connection) == [2]


@pytest.mark.parametrize(
    "scan",
    [
        "read_parquet('{path}', hive_partitioning=false)",
        "read_parquet(['{path}', '{path}'], hive_partitioning=false)",
        "read_csv('{path}', delim='|', header=false, ignore_errors=true, nullstr='', names=['a'], null_padding=true)",
    ],
)
def test_view_text_saved_by_an_earlier_version_is_recognised(adapter, scan, tmp_path):
    old = source_at(tmp_path / "old[1]", 1)
    with duckdb.connect() as connection:
        connection.execute(f"CREATE VIEW nation AS SELECT * FROM {scan.format(path=old.tables['nation'])}")

        register(adapter, connection, source_at(tmp_path / "new", 2), tmp_path / "new")

        assert values(connection) == [2]


@pytest.mark.parametrize(
    ("body", "replaced"),
    [
        ("SELECT * FROM read_parquet('{path}')", True),
        ("SELECT * FROM read_parquet('{path}') WHERE n_nationkey > 0", False),
        ("SELECT * FROM mine", False),
    ],
)
def test_the_database_marker_allows_only_plain_file_views(body, replaced, tmp_path):
    adapter = DuckDBAdapter()
    benchmark = source_at(tmp_path / "data", 2)
    with duckdb.connect() as connection:
        adapter.write_database_marker(connection)
        connection.execute("CREATE TABLE mine AS SELECT 7 AS n_nationkey")
        connection.execute(f"CREATE VIEW nation AS {body.format(path=benchmark.tables['nation'])}")

        if replaced:
            register(adapter, connection, benchmark, tmp_path / "data")
            assert "hive_partitioning" in definition(connection)
        else:
            with pytest.raises(RuntimeError, match="nation"):
                register(adapter, connection, benchmark, tmp_path / "data")


@pytest.mark.parametrize("adapter", range(2), ids=["duckdb", "motherduck"], indirect=True)
def test_a_partitioned_benchbox_view_is_replaced(adapter, tmp_path):
    def partitioned(folder: Path, value: int) -> SimpleNamespace:
        path = folder / "nation" / "n_status=F" / "part-0.parquet"
        path.parent.mkdir(parents=True)
        pq.write_table(pa.table({"n_nationkey": [value]}), path)
        columns = [{"name": "n_nationkey", "type": "INTEGER"}, {"name": "n_status", "type": "VARCHAR"}]
        return SimpleNamespace(tables={"nation": path}, get_schema=lambda: {"nation": {"columns": columns}})

    with duckdb.connect() as connection:
        register(adapter, connection, partitioned(tmp_path / "data", 1), tmp_path / "data")
        register(adapter, connection, partitioned(tmp_path / "other", 2), tmp_path / "other")

        assert values(connection) == [2]


def test_a_benchbox_ducklake_view_is_replaced(adapter, tmp_path):
    with duckdb.connect() as connection:
        connection.execute("ATTACH ':memory:' AS benchbox_lake_0123456789ab")
        connection.execute("CREATE TABLE benchbox_lake_0123456789ab.nation AS SELECT 7 AS n_nationkey")
        connection.execute("CREATE VIEW nation AS SELECT * FROM benchbox_lake_0123456789ab.main.nation")

        register(adapter, connection, source_at(tmp_path / "data", 2), tmp_path / "data")

        assert values(connection) == [2]


@pytest.mark.parametrize("marked", [False, True])
@pytest.mark.parametrize(
    "body",
    [
        "SELECT * FROM duckdb_settings()",
        "SELECT * FROM test_all_types(use_large_enum := true)",
        "SELECT * FROM range(3)",
        "SELECT * FROM my_scan('{path}')",
        "SELECT * FROM my_rows()",
        "SELECT * FROM read_parquet(concat('{path}', ''))",
        "SELECT * FROM read_parquet(list_value(concat('{path}', '')))",
        "SELECT * FROM read_parquet('{path}', hive_partitioning := false)",
        "SELECT * FROM read_parquet('{path}', hive_partitioning=false), mine",
        "SELECT * FROM (VALUES (1)) AS t(n_nationkey)",
        "WITH c AS (SELECT * FROM mine) SELECT * FROM c",
    ],
)
def test_an_unrecognised_view_shape_is_refused_and_never_crashes(body, marked, tmp_path):
    adapter = DuckDBAdapter()
    benchmark = source_at(tmp_path / "data", 1)
    with duckdb.connect() as connection:
        if marked:
            adapter.write_database_marker(connection)
        connection.execute("CREATE TABLE mine AS SELECT 7 AS n_nationkey")
        connection.execute("CREATE MACRO my_scan(p) AS TABLE SELECT * FROM read_parquet(p)")
        connection.execute("CREATE MACRO my_rows() AS TABLE SELECT * FROM mine")
        connection.execute(f"CREATE VIEW nation AS {body.format(path=benchmark.tables['nation'])}")
        before = definition(connection)

        with pytest.raises(RuntimeError, match="will not replace the view.*nation"):
            register(adapter, connection, benchmark, tmp_path / "data")

        assert definition(connection) == before


@pytest.mark.parametrize(
    "sql",
    [None, "", "garbage", "CREATE VIEW nation AS SELECT FROM FROM;", "CREATE VIEW nation AS SELECT 1; SELECT 2;"],
)
def test_view_text_that_does_not_parse_is_refused(sql):
    with pytest.raises(RuntimeError, match="nation"):
        DuckDBAdapter().refuse_unwritten_views([("nation", sql)], ["nation"])


def test_only_the_user_view_is_named_among_views_printed_by_duckdb_1_5():
    scans = {
        "region": "read_parquet('/d/a.parquet', (hive_partitioning = CAST('f' AS BOOLEAN)))",
        "supplier": "read_parquet(main.list_value('/d/a.parquet', '/d/b.parquet'), "
        "(hive_partitioning = CAST('f' AS BOOLEAN)))",
        "nation": "read_parquet('/d/a.parquet', hive_partitioning := CAST('f' AS BOOLEAN))",
    }
    views = [(name, f"CREATE VIEW {name} AS SELECT * FROM {scan};") for name, scan in scans.items()]

    with pytest.raises(RuntimeError, match=r"will not replace the view\(s\) nation:"):
        DuckDBAdapter().refuse_unwritten_views(views, scans)
