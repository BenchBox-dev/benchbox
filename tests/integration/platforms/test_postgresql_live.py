# Copyright 2026 Joe Harris / BenchBox Project
# Licensed under the MIT License. See LICENSE file in the project root for details.


import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import psycopg
import pytest

from benchbox.platforms.postgresql import PostgreSQLAdapter
from tests.unit.core.tuning.fixtures.released_records.export_records import INTERRUPTED, RELEASES, release_command

from .conftest import skip_unless_docker_service

pytestmark = [
    pytest.mark.integration,
    pytest.mark.docker_integration,
    pytest.mark.live_integration,
    pytest.mark.live_postgresql,
]


@pytest.fixture
def postgresql_adapter():
    skip_unless_docker_service("localhost", 5432, platform="PostgreSQL")
    adapter = PostgreSQLAdapter(
        host="localhost",
        port=5432,
        username="benchbox",
        password="benchbox",
        database="benchbox_test",
    )
    adapter.skip_database_management = True
    yield adapter


@pytest.fixture
def postgresql_adapter_with_capture():
    skip_unless_docker_service("localhost", 5432, platform="PostgreSQL")
    adapter = PostgreSQLAdapter(
        host="localhost",
        port=5432,
        username="benchbox",
        password="benchbox",
        database="benchbox_test",
        capture_plans=True,
    )
    adapter.skip_database_management = True
    yield adapter


class TestLivePostgreSQLConnection:
    def test_connection(self, postgresql_adapter):

        connection = postgresql_adapter.create_connection()
        try:
            assert connection is not None
        finally:
            postgresql_adapter.close_connection(connection)

    def test_platform_info(self, postgresql_adapter):

        info = postgresql_adapter.get_platform_info()
        assert info is not None
        assert info["platform_type"] == "postgresql"


class TestLivePostgreSQLQueryExecution:
    def test_create_schema(self, postgresql_adapter):

        connection = postgresql_adapter.create_connection()
        try:
            postgresql_adapter.execute_query(
                connection,
                "CREATE SCHEMA IF NOT EXISTS benchbox_test_schema",
                query_id="Q0",
                benchmark_type="tpch",
            )
            result = postgresql_adapter.execute_query(
                connection,
                "SELECT schema_name FROM information_schema.schemata WHERE schema_name = 'benchbox_test_schema'",
                query_id="Q0",
                benchmark_type="tpch",
            )
            assert result is not None
        finally:
            postgresql_adapter.close_connection(connection)

    def test_execute_query(self, postgresql_adapter):
        connection = postgresql_adapter.create_connection()
        try:
            result = postgresql_adapter.execute_query(
                connection,
                "SELECT 1",
                query_id="Q0",
                benchmark_type="tpch",
            )
            assert result is not None
        finally:
            postgresql_adapter.close_connection(connection)


class TestLivePostgreSQLQueryPlanCapture:
    def test_get_query_plan_returns_json(self, postgresql_adapter):
        connection = postgresql_adapter.create_connection()
        try:
            plan = postgresql_adapter.get_query_plan(connection, "SELECT 1")
            assert plan is not None
            assert len(plan) > 0
            parsed = json.loads(plan)
            assert isinstance(parsed, list)
            assert len(parsed) > 0
        finally:
            postgresql_adapter.close_connection(connection)

    def test_capture_query_plan_returns_dag(self, postgresql_adapter_with_capture):
        adapter = postgresql_adapter_with_capture
        connection = adapter.create_connection()
        try:
            plan, capture_ms = adapter.capture_query_plan(connection, "SELECT 1", "q_test")
            assert plan is not None, "Expected a QueryPlanDAG but got None"
            assert capture_ms >= 0.0
            assert plan.logical_root is not None
        finally:
            adapter.close_connection(connection)

    def test_capture_query_plan_has_fingerprint(self, postgresql_adapter_with_capture):
        adapter = postgresql_adapter_with_capture
        connection = adapter.create_connection()
        try:
            plan, _ = adapter.capture_query_plan(connection, "SELECT 1", "q_fp")
            assert plan is not None
            assert plan.plan_fingerprint
            assert len(plan.plan_fingerprint) == 64
        finally:
            adapter.close_connection(connection)

    def test_capture_query_plan_fingerprint_stable(self, postgresql_adapter_with_capture):
        adapter = postgresql_adapter_with_capture
        connection = adapter.create_connection()
        try:
            plan1, _ = adapter.capture_query_plan(connection, "SELECT 1", "q_fp_a")
            plan2, _ = adapter.capture_query_plan(connection, "SELECT 1", "q_fp_b")
            assert plan1 is not None
            assert plan2 is not None
            assert plan1.plan_fingerprint == plan2.plan_fingerprint
        finally:
            adapter.close_connection(connection)


@pytest.fixture
def refresh_schemas():
    import uuid

    skip_unless_docker_service("localhost", 5432, platform="PostgreSQL")
    suffix = uuid.uuid4().hex[:8]
    adapters = []
    connections = []
    for role in ("native", "values", "atomic"):
        adapter = PostgreSQLAdapter(
            host="localhost",
            port=5432,
            username="benchbox",
            password="benchbox",
            database="benchbox_test",
            schema=f"rf1_{role}_{suffix}",
        )
        adapter.skip_database_management = True
        connection = adapter.create_connection()
        adapters.append(adapter)
        connections.append(connection)
    opened: list = []
    yield {
        **dict(zip(("native", "values", "atomic"), zip(adapters, connections, strict=True), strict=True)),
        "opened": opened,
    }
    for stream in opened:
        stream.rollback()
        stream.close()
    for adapter, connection in zip(adapters, connections, strict=True):
        connection.rollback()
        connection.execute(f'DROP SCHEMA IF EXISTS "{adapter.schema}" CASCADE')
        connection.commit()
        adapter.close_connection(connection)


def _refresh_connection(adapter, connection, *, native: bool, opened: list):
    from unittest.mock import MagicMock

    from benchbox.platforms.base.connection_wrappers import PlatformAdapterConnection

    stream = adapter.new_stream_connection(connection)
    opened.append(stream)
    return PlatformAdapterConnection(stream, adapter if native else MagicMock(), maintenance_mode=True)


@pytest.mark.slow
class TestLivePostgreSQLTPCHRefreshIngest:
    def test_native_rf1_matches_values_path_for_every_column(self, refresh_schemas, tmp_path):
        from tests.integration._tpch_refresh_utils import _check_native_rf1_matches_values, _load_sf001_base_postgres

        native = refresh_schemas["native"]
        values = refresh_schemas["values"]

        _check_native_rf1_matches_values(
            _refresh_connection(*native, native=True, opened=refresh_schemas["opened"]),
            _refresh_connection(*values, native=False, opened=refresh_schemas["opened"]),
            tmp_path,
            _load_sf001_base_postgres,
        )

    def test_native_rf1_bad_row_leaves_no_rows_and_connection_usable(self, refresh_schemas, tmp_path):
        from tests.integration._tpch_refresh_utils import _check_rf1_bad_row_is_atomic, _load_sf001_base_postgres

        refresh_connection = _refresh_connection(
            *refresh_schemas["atomic"], native=True, opened=refresh_schemas["opened"]
        )

        _check_rf1_bad_row_is_atomic(refresh_connection, tmp_path, _load_sf001_base_postgres)

        assert refresh_connection.execute("SELECT 1").fetchone()[0] == 1


def _connect(database: str):
    return psycopg.connect(
        host="localhost", port=5432, user="benchbox", password="benchbox", dbname=database, autocommit=True
    )


def _row_counts(database: str) -> dict[str, int]:
    with _connect(database) as connection:
        names = connection.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public'").fetchall()
        return {name: connection.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0] for (name,) in names}


@pytest.fixture
def user_database():
    skip_unless_docker_service("localhost", 5432, platform="PostgreSQL")
    name = f"benchbox_user_{uuid.uuid4().hex[:8]}"
    with _connect("postgres") as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    yield name
    with _connect("postgres") as admin:
        admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def _tpch_options(database: str, output: Path, *extra: str, username: str = "benchbox") -> list[str]:
    options = {"host": "localhost", "port": 5432, "username": username, "password": "benchbox", "database": database}
    arguments = ["--benchmark", "tpch", "--scale", "0.01", "--phases", "generate,load", "--non-interactive"]
    arguments += ["--output", str(output), *extra]
    for name, value in options.items():
        arguments += ["--platform-option", f"{name}={value}"]
    return arguments


def _run(command: list[str], output: Path) -> subprocess.CompletedProcess[str]:
    environment = {**os.environ, "BENCHBOX_RESULTS_DIR": str(output / "results")}
    return subprocess.run(command, capture_output=True, text=True, timeout=600, env=environment, cwd=output)


def _run_tpch(database: str, output: Path, *extra: str, username: str = "benchbox") -> subprocess.CompletedProcess[str]:
    command = [sys.executable, "-m", "benchbox.cli.main", "run", "--platform", "postgresql"]
    return _run([*command, *_tpch_options(database, output, *extra, username=username)], output)


_PARTITIONED_TUNING = """
primary_keys: {enabled: false}
foreign_keys: {enabled: false}
table_tunings:
  lineitem:
    table_name: lineitem
    partitioning: [{name: l_shipdate, type: DATE, order: 1}]
  orders:
    table_name: orders
    partitioning: [{name: o_orderdate, type: DATE, order: 1}]
"""


def _create_user_tables(database: str) -> None:
    with _connect(database) as connection:
        connection.execute("CREATE TABLE orders (id integer, note text)")
        connection.execute("INSERT INTO orders VALUES (1, 'mine'), (2, 'mine'), (3, 'mine')")
        connection.execute("CREATE TABLE customer (id integer, name text)")
        connection.execute("INSERT INTO customer VALUES (1, 'Ada'), (2, 'Grace')")


def _table_id(database: str, table: str) -> int:
    with _connect(database) as connection:
        return connection.execute("SELECT %s::regclass::oid::bigint", (table,)).fetchone()[0]


class TestLivePostgreSQLExistingDatabase:
    def test_users_own_tables_with_benchmark_names_are_not_dropped(self, user_database, tmp_path):
        _create_user_tables(user_database)

        run = _run_tpch(user_database, tmp_path)

        output = run.stdout + run.stderr
        assert _row_counts(user_database) == {"orders": 3, "customer": 2}, output[-6000:]
        assert run.returncode != 0
        message = " ".join(output.split())
        assert f"database '{user_database}'" in message
        assert "no BenchBox marker" in message

    def test_a_table_the_role_cannot_read_keeps_the_database(self, user_database, tmp_path):
        role = f"{user_database}_owner"
        with _connect("postgres") as admin:
            admin.execute(f"CREATE ROLE \"{role}\" LOGIN PASSWORD 'benchbox'")
            admin.execute(f'ALTER DATABASE "{user_database}" OWNER TO "{role}"')
        try:
            with _connect(user_database) as connection:
                connection.execute("CREATE TABLE payroll (id integer)")
                connection.execute("INSERT INTO payroll VALUES (1), (2)")
            first = _run_tpch(user_database, tmp_path, username=role)
            assert first.returncode == 0, (first.stdout + first.stderr)[-6000:]
            with _connect(user_database) as connection:
                connection.execute("DROP TABLE lineitem")

            second = _run_tpch(user_database, tmp_path, username=role)

            output = second.stdout + second.stderr
            with _connect(user_database) as connection:
                assert connection.execute("SELECT count(*) FROM payroll").fetchone() == (2,), output[-6000:]
            assert second.returncode != 0
            assert "payroll" in output
        finally:
            with _connect("postgres") as admin:
                admin.execute(f'DROP DATABASE IF EXISTS "{user_database}" WITH (FORCE)')
                admin.execute(f'DROP ROLE "{role}"')

    def test_force_datagen_replaces_the_users_tables(self, user_database, tmp_path):
        _create_user_tables(user_database)

        run = _run_tpch(user_database, tmp_path, "--force", "datagen")

        assert run.returncode == 0, (run.stdout + run.stderr)[-6000:]
        assert _row_counts(user_database)["orders"] == 15000

    def test_forced_rerun_accepts_partitions_and_extension_tables_and_refuses_an_unrelated_partitioned_table(
        self, user_database, tmp_path
    ):
        tuning = tmp_path / "partitioned.yaml"
        tuning.write_text(_PARTITIONED_TUNING, encoding="utf-8")
        options = ("--tuning", str(tuning), "--force", "datagen")
        first = _run_tpch(user_database, tmp_path, *options)
        assert first.returncode == 0, (first.stdout + first.stderr)[-6000:]
        with _connect(user_database) as connection:
            connection.execute("CREATE TABLE spatial_ref_sys (srid integer)")
            connection.execute("ALTER EXTENSION plpgsql ADD TABLE spatial_ref_sys")
            connection.execute("CREATE FUNCTION extension_func() RETURNS integer LANGUAGE sql AS 'SELECT 1'")
            connection.execute("ALTER EXTENSION plpgsql ADD FUNCTION extension_func()")
        second = _run_tpch(user_database, tmp_path, *options)
        assert second.returncode == 0, (second.stdout + second.stderr)[-6000:]
        loaded = _row_counts(user_database)
        assert "spatial_ref_sys" not in loaded
        with _connect(user_database) as connection:
            assert connection.execute(
                "SELECT count(*) > 1 FROM pg_inherits WHERE inhparent = 'lineitem'::regclass"
            ).fetchone()[0]
            connection.execute("CREATE TABLE payroll (id integer) PARTITION BY RANGE (id)")
            connection.execute("CREATE TABLE payroll_1 PARTITION OF payroll FOR VALUES FROM (1) TO (9)")
            connection.execute("INSERT INTO payroll VALUES (1), (2)")

        refused = _run_tpch(user_database, tmp_path, *options)

        assert refused.returncode != 0
        assert "belong to this benchmark (payroll)" in " ".join((refused.stdout + refused.stderr).split())
        assert _row_counts(user_database) == {**loaded, "payroll": 2, "payroll_1": 2}

    @pytest.mark.parametrize(
        ("ddl", "description", "probe", "expected"),
        [
            (
                "CREATE SEQUENCE order_numbers START WITH 42",
                "sequence public.order_numbers",
                "SELECT nextval('order_numbers')",
                (42,),
            ),
            (
                "CREATE FUNCTION orders_view() RETURNS integer LANGUAGE sql AS 'SELECT 42'",
                "function public.orders_view",
                "SELECT orders_view()",
                (42,),
            ),
            (
                "CREATE PROCEDURE refresh() LANGUAGE plpgsql AS 'BEGIN NULL; END;'",
                "procedure public.refresh",
                "SELECT to_regprocedure('refresh()') IS NOT NULL",
                (True,),
            ),
        ],
        ids=["sequence", "function", "procedure"],
    )
    def test_forced_rerun_preserves_an_unrelated_standalone_object(
        self, user_database, tmp_path, ddl, description, probe, expected
    ):
        first = _run_tpch(user_database, tmp_path)
        assert first.returncode == 0, (first.stdout + first.stderr)[-6000:]
        orders_id = _table_id(user_database, "orders")
        with _connect(user_database) as connection:
            connection.execute(ddl)

        refused = _run_tpch(user_database, tmp_path, "--force", "datagen")

        output = " ".join((refused.stdout + refused.stderr).split())
        assert refused.returncode != 0, output[-6000:]
        assert description in output
        assert _table_id(user_database, "orders") == orders_id
        with _connect(user_database) as connection:
            assert connection.execute(probe).fetchone() == expected

    def test_incomplete_benchbox_database_is_rebuilt_without_force(self, user_database, tmp_path):
        first = _run_tpch(user_database, tmp_path)
        assert first.returncode == 0, (first.stdout + first.stderr)[-6000:]
        exported = [path.read_text(encoding="utf-8") for path in (tmp_path / "results").rglob("*.json")]
        assert exported
        assert not [text for text in exported if "benchbox_database_marker" in text]
        complete = _row_counts(user_database)
        with _connect(user_database) as connection:
            connection.execute("DROP TABLE lineitem")

        second = _run_tpch(user_database, tmp_path)

        assert second.returncode == 0, (second.stdout + second.stderr)[-6000:]
        assert _row_counts(user_database) == complete

    def test_complete_database_without_a_marker_is_reused(self, user_database, tmp_path):
        first = _run_tpch(user_database, tmp_path)
        assert first.returncode == 0, (first.stdout + first.stderr)[-6000:]
        with _connect(user_database) as connection:
            connection.execute("DROP TABLE benchbox_database_marker")
        before = _table_id(user_database, "orders")

        second = _run_tpch(user_database, tmp_path)

        assert second.returncode == 0, (second.stdout + second.stderr)[-6000:]
        assert _table_id(user_database, "orders") == before


_RELEASED_TUNINGS = Path(__file__).parents[2] / "unit" / "core" / "tuning" / "fixtures" / "released_records"


def _load_with_release(release: str, database: str, output: Path, tuning: str, *, stop: str = "") -> None:
    options = _tpch_options(database, output, "--tuning", tuning)
    run = _run(release_command(release, "postgresql", *options, stop=stop), output)
    assert run.returncode == (INTERRUPTED if stop else 0), (run.stdout + run.stderr)[-6000:]


@pytest.mark.slow
@pytest.mark.parametrize("release", RELEASES)
class TestLivePostgreSQLReleasedTuningRecords:
    def test_complete_tuned_load_is_reused(self, user_database, tmp_path, release):
        tuning = str(_RELEASED_TUNINGS / "primary_keys.yaml")
        _load_with_release(release, user_database, tmp_path, tuning)
        before = _table_id(user_database, "orders")

        run = _run_tpch(user_database, tmp_path, "--tuning", tuning)

        assert run.returncode == 0, (run.stdout + run.stderr)[-6000:]
        assert _table_id(user_database, "orders") == before

    def test_interrupted_tuned_load_is_not_reused(self, user_database, tmp_path, release):
        tuning = str(_RELEASED_TUNINGS / "primary_keys.yaml")
        _load_with_release(release, user_database, tmp_path, tuning, stop="mid-load")
        before = _table_id(user_database, "orders")

        run = _run_tpch(user_database, tmp_path, "--tuning", tuning)

        output = (run.stdout + run.stderr)[-6000:]
        assert run.returncode != 0 or _table_id(user_database, "orders") != before, output

    def test_untuned_load_is_reused_only_by_an_untuned_run(self, user_database, tmp_path, release):
        _load_with_release(release, user_database, tmp_path, "notuning")
        before = _table_id(user_database, "orders")

        untuned = _run_tpch(user_database, tmp_path)

        assert untuned.returncode == 0, (untuned.stdout + untuned.stderr)[-6000:]
        assert _table_id(user_database, "orders") == before

        tuned = _run_tpch(user_database, tmp_path, "--tuning", str(_RELEASED_TUNINGS / "primary_keys.yaml"))

        output = (tuned.stdout + tuned.stderr)[-6000:]
        assert tuned.returncode != 0 or _table_id(user_database, "orders") != before, output


def _is_clustered(database: str, table: str) -> bool:
    with _connect(database) as connection:
        query = "SELECT EXISTS (SELECT 1 FROM pg_index WHERE indrelid = %s::regclass AND indisclustered)"
        return connection.execute(query, (table,)).fetchone()[0]


def _probe_state(database: str) -> dict:
    with _connect(database) as connection:
        tables = connection.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public'").fetchall()
        data = {}
        for (table,) in sorted(tables):
            if not table.startswith("benchbox_"):
                query = f'SELECT count(*), sum(hashtext(t::text)::bigint) FROM "{table}" t'
                data[table] = tuple(connection.execute(query).fetchone())
        indexes = connection.execute(
            "SELECT indexdef FROM pg_indexes WHERE schemaname = 'public' AND tablename = 'lineitem'"
        ).fetchall()
        analyzed = connection.execute("SELECT count(*) FROM pg_stats WHERE schemaname = 'public'").fetchone()[0]
    return {"data": data, "lineitem_indexes": indexes, "column_statistics": analyzed}


def _report(label: str, run: subprocess.CompletedProcess[str]) -> str:
    wanted = ("❌", "Reus", "Creating database schema", "Loading benchmark data", "Refus", "violates", "SUCCESS")
    lines = [line for line in (run.stdout + run.stderr).splitlines() if any(word in line for word in wanted)]
    return f"PROBE {label} rc={run.returncode}\n" + "\n".join(f"PROBE   {line[:200]}" for line in lines[:25])


@pytest.mark.slow
def test_probe(tmp_path):
    skip_unless_docker_service("localhost", 5432, platform="PostgreSQL")
    names = [f"benchbox_probe_{index}_{uuid.uuid4().hex[:6]}" for index in range(5)]
    with _connect("postgres") as admin:
        for name in names:
            admin.execute(f'CREATE DATABASE "{name}"')
    report = []
    try:
        stopped, complete, with_release, with_develop, with_tuned = names
        clustered = str(_RELEASED_TUNINGS / "clustered.yaml")
        keys = str(_RELEASED_TUNINGS / "constraints.yaml")
        for folder in ("a", "b", "c", "d", "e", "f"):
            (tmp_path / folder).mkdir()

        _load_with_release("0.6.0", stopped, tmp_path / "a", clustered, stop="before-last-tuning-step")
        report.append(f"PROBE stopped 0.6.0: {_probe_state(stopped)}")
        _load_with_release("0.6.0", complete, tmp_path / "b", clustered)
        report.append(f"PROBE complete 0.6.0: {_probe_state(complete)}")

        options = _tpch_options(stopped, tmp_path / "c", "--tuning", clustered)
        opened = _run(release_command("0.6.1", "postgresql", *options), tmp_path / "c")
        report.append(_report("released 0.6.1 opens stopped 0.6.0", opened))
        report.append(f"PROBE after 0.6.1: {_probe_state(stopped)}")

        options = _tpch_options(with_release, tmp_path / "d", "--tuning", keys)
        released = _run(release_command("0.6.1", "postgresql", *options), tmp_path / "d")
        report.append(_report("released 0.6.1 loads with foreign keys", released))
        report.append(f"PROBE   rows: {_row_counts(with_release)}")

        developed = _run_tpch(with_develop, tmp_path / "e", "--tuning", keys)
        report.append(_report("develop loads with foreign keys", developed))
        report.append(f"PROBE   rows: {_row_counts(with_develop)}")

        tuned = _run_tpch(with_tuned, tmp_path / "f", "--tuning", "tuned")
        report.append(_report("develop loads with --tuning tuned", tuned))
        report.append(f"PROBE   rows: {_row_counts(with_tuned)}")
    finally:
        with _connect("postgres") as admin:
            for name in names:
                admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        print("\n".join(report))
    raise AssertionError("\n".join(report))
