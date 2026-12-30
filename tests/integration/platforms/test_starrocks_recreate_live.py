import os
import uuid

import pymysql
import pytest

from benchbox.platforms.starrocks import StarRocksAdapter

from .common import connect_managing_database, create_one_row_table, fetch_rows
from .conftest import skip_unless_docker_service

pytestmark = [
    pytest.mark.integration,
    pytest.mark.docker_integration,
    pytest.mark.live_integration,
    pytest.mark.live_starrocks,
]

_ONE_REPLICA = " DISTRIBUTED BY HASH(id) BUCKETS 1 PROPERTIES ('replication_num'='1')"


def _starrocks_port() -> int:
    port = int(os.getenv("STARROCKS_HOST_PORT", "19030"))
    skip_unless_docker_service("localhost", port, platform="StarRocks")
    return port


@pytest.fixture
def shared_database():
    database = f"benchbox_recreate_{uuid.uuid4().hex[:12]}"
    connection = pymysql.connect(host="localhost", port=_starrocks_port(), user="root", password="", autocommit=True)
    try:
        fetch_rows(connection, f"CREATE DATABASE {database}")
        create_one_row_table(connection, f"{database}.lineitem", _ONE_REPLICA)
        yield database, connection
    finally:
        fetch_rows(connection, f"DROP DATABASE IF EXISTS {database} FORCE")
        connection.close()


def _forced_run(database: str, **options) -> None:
    connect_managing_database(
        StarRocksAdapter(
            host="localhost",
            port=_starrocks_port(),
            username="root",
            password="",
            database=database,
            http_port=int(os.getenv("STARROCKS_HTTP_PORT", "18040")),
            force_recreate=True,
            **options,
        )
    )


def _tables(connection, database: str) -> set[str]:
    return {row[0] for row in fetch_rows(connection, f"SHOW TABLES FROM {database}")}


class TestLiveStarRocksForcedRecreate:
    def test_unrelated_table_stops_the_run_and_nothing_changes(self, shared_database):
        database, connection = shared_database
        create_one_row_table(connection, f"{database}.payroll", _ONE_REPLICA)

        with pytest.raises(RuntimeError, match=r"do not belong to this benchmark \(payroll\)"):
            _forced_run(database)

        assert _tables(connection, database) == {"lineitem", "payroll"}
        for table in ("lineitem", "payroll"):
            assert fetch_rows(connection, f"SELECT id FROM {database}.{table}") == [(1,)]

    def test_drop_unrelated_tables_replaces_the_whole_database(self, shared_database):
        database, connection = shared_database
        create_one_row_table(connection, f"{database}.payroll", _ONE_REPLICA)

        _forced_run(database, drop_unrelated_tables=True)

        assert _tables(connection, database) == set()

    def test_benchmark_only_database_is_replaced_without_the_option(self, shared_database):
        database, connection = shared_database

        _forced_run(database)

        assert _tables(connection, database) == set()
