from __future__ import annotations

import os
import uuid
from datetime import datetime

import duckdb
import pytest

from benchbox.core.tpcdi.etl.ingest_spec import IngestSpec

from .conftest import skip_unless_docker_service

pytestmark = [pytest.mark.integration, pytest.mark.docker_integration, pytest.mark.live_integration, pytest.mark.tpcdi]

COLUMNS = (
    ("id", "INTEGER"),
    ("n", "INTEGER"),
    ("big", "BIGINT"),
    ("d", "DATE"),
    ("m", "DECIMAL(10,2)"),
    ("ts", "TIMESTAMP"),
    ("b", "BOOLEAN"),
    ("s", "VARCHAR"),
)
SPEC = IngestSpec("probe", "|", "", "", "", False, False, COLUMNS)
GOOD = "1|5|7|2020-01-01|1.25|2020-01-01 10:11:12|true|text"
ACCEPTED = [
    GOOD,
    "2|||||||",
    "3|-2147483648|9223372036854775807|1800-01-01|99999999.99|1800-01-01 00:00:00|false|x",
    "4| 5 | 7 | 2020-01-01 | 1.25 | 2020-01-01 10:11:12 |true| x ",
]
REJECTED = {
    "bad_integer": ("n", "2|abc|7|2020-01-01|1.25|2020-01-01 10:11:12|true|x"),
    "overflow_integer": ("n", "2|99999999999|7|2020-01-01|1.25|2020-01-01 10:11:12|true|x"),
    "bad_date": ("d", "2|5|7|2020-13-45|1.25|2020-01-01 10:11:12|true|x"),
    "over_long_decimal": ("m", "2|5|7|2020-01-01|123456789012.25|2020-01-01 10:11:12|true|x"),
}


def starrocks_adapter(database: str):
    from benchbox.platforms.starrocks import StarRocksAdapter

    port = int(os.getenv("STARROCKS_HOST_PORT", "19030"))
    if not os.environ.get("BENCHBOX_REQUIRE_STARROCKS"):
        skip_unless_docker_service("localhost", port, platform="StarRocks")
    http_port = int(os.getenv("STARROCKS_HTTP_PORT", "18040"))
    return StarRocksAdapter(host="localhost", port=port, http_port=http_port, database=database)


def doris_adapter(database: str):
    from benchbox.platforms.doris import DorisAdapter

    port = int(os.getenv("DORIS_HOST_PORT", "19031"))
    if not os.environ.get("BENCHBOX_REQUIRE_DORIS"):
        skip_unless_docker_service("localhost", port, platform="Doris")
    return DorisAdapter(
        host="localhost",
        port=port,
        http_port=int(os.getenv("DORIS_HTTP_PORT", "18030")),
        be_http_port=int(os.getenv("DORIS_BE_HTTP_PORT", "18040")),
        database=database,
    )


@pytest.fixture(
    scope="module",
    params=[
        pytest.param(starrocks_adapter, marks=pytest.mark.live_starrocks, id="starrocks"),
        pytest.param(doris_adapter, marks=pytest.mark.live_doris, id="doris"),
    ],
)
def loader(request):
    pytest.importorskip("pymysql")
    adapter = request.param(f"tpcdi_values_{uuid.uuid4().hex[:12]}")
    connection = adapter.create_connection()
    try:
        yield adapter.tpcdi_hooks(), connection
    finally:
        connection.close()
        adapter.drop_database()


def load(loader, tmp_path, relation: str, rows: list[str]) -> str:
    hooks, connection = loader
    path = tmp_path / f"{relation}.txt"
    path.write_text("".join(f"{row}\n" for row in rows), encoding="utf-8")
    hooks.create_staging_table(connection, relation, hooks.staging_columns(SPEC))
    hooks.copy_file(connection, relation, SPEC, str(path))
    return str(path)


def normalized(row) -> tuple:
    values = (int(value) if isinstance(value, bool) else value for value in row)
    return tuple(value.isoformat(" ") if isinstance(value, datetime) else str(value) for value in values)


def test_accepted_values_load_as_duckdb_reads_them(loader, tmp_path):
    hooks, connection = loader
    path = load(loader, tmp_path, "accepted", ACCEPTED)

    expected = duckdb.execute(
        "SELECT * FROM read_csv(?, delim = '|', header = false, quote = '', escape = '', nullstr = '', "
        f"columns = {dict(COLUMNS)}) ORDER BY id",
        [path],
    ).fetchall()
    loaded = hooks.execute(connection, "SELECT * FROM accepted ORDER BY id").fetchall()

    assert [normalized(row) for row in loaded] == [normalized(row) for row in expected]


@pytest.mark.parametrize("name", REJECTED)
def test_a_value_that_cannot_be_converted_fails_the_load(loader, tmp_path, name, request):
    hooks, connection = loader
    column, row = REJECTED[name]

    named = rf"column {column} in {name}\.txt"
    if name == "over_long_decimal" or request.node.callspec.params["loader"] is not starrocks_adapter:
        named += "|too many filtered rows"

    with pytest.raises(RuntimeError, match=named):
        load(loader, tmp_path, name, [GOOD, row])

    assert hooks.execute(connection, f"SELECT count(*) FROM {name}").fetchall()[0][0] == 0
