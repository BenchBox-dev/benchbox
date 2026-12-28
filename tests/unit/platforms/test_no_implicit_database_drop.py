from __future__ import annotations

import sqlite3
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from benchbox.platforms.base.drop_scope import unlisted_postgres_relations
from benchbox.platforms.redshift import RedshiftAdapter

pytestmark = [pytest.mark.unit, pytest.mark.fast]

BENCHMARK = SimpleNamespace(get_schema=lambda: {"orders": {}, "lineitem": {}}, scale_factor=1.0)


class _AbortedTransaction(RuntimeError):
    sqlstate = "25P02"


class _Server:
    autocommit = True

    def __init__(self, *, public=(), other=(), external_schemas=(), deny=None):
        self.public = list(public)
        self.other = list(other)
        self.external_schemas = list(external_schemas)
        self.deny = deny
        self.aborted = False
        self.statements = []
        self.params = None

    def cursor(self):
        return self

    def execute(self, sql, params=None):
        sql = " ".join(sql.split())
        self.statements.append(sql)
        self.params = params
        if self.aborted:
            raise _AbortedTransaction("current transaction is aborted")
        if self.deny and self.deny in sql:
            raise PermissionError("denied")

    def fetchone(self):
        return (1,) if "pg_database" in self.statements[-1] else None

    def fetchall(self):
        sql = self.statements[-1]
        if "FROM pg_class" in sql:
            assert self.params == ("public",)
            return [tuple(name.split(".")) for name in self.other]
        if "information_schema.tables" in sql:
            return [(name,) for name in self.public]
        if "svv_external_schemas" in sql:
            return [(name,) for name in self.external_schemas if name != self.params[0]]
        return []

    def rollback(self):
        self.aborted = False

    def close(self):
        pass

    @property
    def dropped(self):
        return [sql for sql in self.statements if sql.startswith("DROP")]


@pytest.fixture
def redshift(monkeypatch):
    monkeypatch.setattr("benchbox.platforms.redshift.redshift_connector", MagicMock())
    monkeypatch.setattr("benchbox.platforms.redshift.get_dependency_group_packages", lambda platform: [])

    def make(server, *, table_mode="native", **config):
        adapter = RedshiftAdapter(
            host="c.x.us-east-1.redshift.amazonaws.com", username="u", password="p", database="analytics", **config
        )
        adapter.table_mode = table_mode
        adapter.benchmark_instance = BENCHMARK
        monkeypatch.setattr(adapter, "_resolve_connect_timeout", lambda: 10)
        monkeypatch.setattr(adapter, "_connect_with_driver", lambda *a, **k: server)
        monkeypatch.setattr(adapter, "_create_admin_connection", lambda *a, **k: server)
        return adapter

    return make


@pytest.mark.parametrize("table_mode", ["native", "external"])
def test_empty_schema_loads_into_the_existing_database(redshift, table_mode):
    server = _Server(other=["finance.ledger"])
    adapter = redshift(server, table_mode=table_mode)
    adapter.create_connection()
    assert server.dropped == []
    assert adapter.database_was_reused is False


@pytest.mark.parametrize(
    ("server", "named"),
    [
        (_Server(public=["orders"], other=["finance.ledger"]), "finance.ledger"),
        (_Server(public=["orders"], other=["public.revenue_view"]), "public.revenue_view"),
        (_Server(public=["orders"], external_schemas=["public_external", "lake"]), "external schema lake"),
    ],
)
def test_other_data_in_the_database_blocks_the_drop(redshift, server, named):
    with pytest.raises(RuntimeError, match=f"refusing to drop the database.*{named}.*drop_unrelated_tables"):
        redshift(server).create_connection()
    assert server.dropped == []


@pytest.mark.parametrize("denied", ["pg_class", "svv_external_schemas"])
def test_database_that_cannot_be_inspected_is_not_dropped(redshift, denied):
    server = _Server(public=["orders"], deny=denied)
    with pytest.raises(RuntimeError, match="Could not check existing database 'analytics': denied"):
        redshift(server).create_connection()
    assert server.dropped == []


def test_database_whose_tables_cannot_be_listed_is_not_dropped(redshift, monkeypatch):
    server = _Server(public=["orders", "ledger"], deny="information_schema.tables")
    adapter = redshift(server)
    tuning = SimpleNamespace(is_valid=False, errors=["mismatch"], warnings=[])
    monkeypatch.setattr(adapter, "_validate_database_tunings", lambda **_: tuning)
    with pytest.raises(RuntimeError, match="Could not check existing database 'analytics': denied"):
        adapter.create_connection()
    assert server.dropped == []


def test_incomplete_database_without_a_marker_is_refused(redshift):
    server = _Server(public=["orders"])
    with pytest.raises(RuntimeError, match="database 'analytics'.*no BenchBox marker"):
        redshift(server).create_connection()
    assert server.dropped == []


def test_incomplete_benchbox_database_is_still_recreated(redshift):
    server = _Server(public=["orders", "benchbox_database_marker"], external_schemas=["public_external"])
    redshift(server).create_connection()
    assert server.dropped == ['DROP DATABASE "analytics"']


def test_force_recreate_refuses_to_delete_other_data(redshift):
    server = _Server(public=["orders"], other=["finance.ledger"])
    with pytest.raises(RuntimeError, match="refusing to drop the database.*finance.ledger"):
        redshift(server, force_recreate=True).create_connection()
    assert server.dropped == []


def test_force_recreate_with_the_explicit_option_drops_other_data(redshift):
    server = _Server(public=["orders"], other=["finance.ledger"])
    redshift(server, force_recreate=True, drop_unrelated_tables=True).create_connection()
    assert server.dropped == ['DROP DATABASE "analytics"']


@pytest.mark.parametrize("aborted", [False, True])
def test_postgresql_ignores_extension_objects_and_cedardb_does_not_ask(aborted):
    from benchbox.platforms.cedardb import CedarDBAdapter
    from benchbox.platforms.postgresql import PostgreSQLAdapter

    for adapter_class, asks in ((PostgreSQLAdapter, True), (CedarDBAdapter, False)):
        server = _Server(other=["sales.invoices"])
        server.aborted = aborted
        adapter = adapter_class.__new__(adapter_class)
        adapter.schema = "public"
        assert adapter.unlisted_objects_in_database(server) == ["sales.invoices"]
        assert not server.aborted
        assert ("pg_depend" in server.statements[-1]) is asks
        assert len(server.statements) == (2 if aborted else 1)
        server.deny = "pg_class"
        with pytest.raises(PermissionError):
            adapter.unlisted_objects_in_database(server)
        assert len(server.statements) == (3 if aborted else 2)


def test_a_table_the_role_cannot_access_is_reported_in_the_runs_own_schema():
    with closing(sqlite3.connect(":memory:")) as db:
        db.create_function("left", 2, lambda text, length: text[:length])
        db.executescript(
            """
            ATTACH ':memory:' AS information_schema;
            CREATE TABLE information_schema.tables (table_schema, table_name);
            INSERT INTO information_schema.tables VALUES ('public', 'orders');
            CREATE TABLE pg_namespace (oid, nspname);
            INSERT INTO pg_namespace VALUES (1, 'public'), (2, 'sales');
            CREATE TABLE pg_class (oid, relname, relnamespace, relkind);
            INSERT INTO pg_class VALUES
                (10, 'orders', 1, 'r'), (11, 'payroll', 1, 'r'), (12, 'orders_key', 1, 'i'), (13, 'invoices', 2, 'r');
            """
        )
        cursor = db.cursor()
        connection = SimpleNamespace(
            cursor=lambda: SimpleNamespace(
                execute=lambda sql, params: cursor.execute(sql.replace("%s", "?"), params),
                fetchall=cursor.fetchall,
                close=cursor.close,
            )
        )

        assert sorted(unlisted_postgres_relations(connection, "public", extensions=False)) == [
            "public.payroll",
            "sales.invoices",
        ]


def test_synapse_lists_everything_the_configured_schema_check_does_not_cover():
    import duckdb

    from benchbox.platforms.azure_synapse import AzureSynapseAdapter

    adapter = AzureSynapseAdapter.__new__(AzureSynapseAdapter)
    adapter.schema = "dbo"
    adapter.benchmark_instance = BENCHMARK
    with duckdb.connect() as db:
        db.execute("CREATE SCHEMA sys; CREATE SCHEMA dbo; CREATE TABLE dbo.orders (id INT)")
        db.execute("CREATE TABLE sys.schemas AS SELECT * FROM (VALUES (1, 'dbo'), (2, 'finance')) t(schema_id, name)")
        db.execute(
            "CREATE TABLE sys.objects AS SELECT * FROM (VALUES "
            "(1, 'orders', 'U', 0), (1, 'revenue_view', 'V', 0), (1, 'lake_events', 'ET', 0), "
            "(1, 'LineItem', 'ET', 0), (2, 'lineitem', 'ET', 0), "
            "(2, 'ledger', 'U', 0), (2, 'archive', 'ET', 0), (2, 'pk_ledger', 'PK', 0), (2, 'shipped', 'U', 1)"
            ") t(schema_id, name, type, is_ms_shipped)"
        )
        assert sorted(adapter.unlisted_objects_in_database(db)) == [
            "dbo.lake_events",
            "dbo.revenue_view",
            "finance.archive",
            "finance.ledger",
            "finance.lineitem",
        ]
