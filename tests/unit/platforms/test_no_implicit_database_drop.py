from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from benchbox.platforms.redshift import RedshiftAdapter

pytestmark = [pytest.mark.unit, pytest.mark.fast]

BENCHMARK = SimpleNamespace(get_schema=lambda: {"orders": {}, "lineitem": {}}, scale_factor=1.0)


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
            raise RuntimeError("current transaction is aborted")
        if self.deny and self.deny in sql:
            raise PermissionError("denied")

    def fetchone(self):
        return (1,) if "pg_database" in self.statements[-1] else None

    def fetchall(self):
        sql = self.statements[-1]
        if "information_schema.tables" in sql:
            return [(name,) for name in self.public]
        if "FROM pg_class" in sql:
            assert self.params == ("public",)
            return [tuple(name.split(".")) for name in self.other]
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
    with pytest.raises(RuntimeError, match=f"refusing to drop the database.*{named}.*--force datagen"):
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
    server = _Server(public=["orders", "benchbox_tuning_metadata"], external_schemas=["public_external"])
    redshift(server).create_connection()
    assert server.dropped == ['DROP DATABASE "analytics"']


def test_force_recreate_still_drops(redshift):
    server = _Server(public=["orders"], other=["finance.ledger"])
    redshift(server, force_recreate=True).create_connection()
    assert server.dropped == ['DROP DATABASE "analytics"']


def test_postgresql_ignores_extension_objects_and_cedardb_does_not_ask(monkeypatch):
    from benchbox.platforms.cedardb import CedarDBAdapter
    from benchbox.platforms.postgresql import PostgreSQLAdapter

    for adapter_class, asks in ((PostgreSQLAdapter, True), (CedarDBAdapter, False)):
        server = _Server(other=["sales.invoices"])
        server.aborted = True
        adapter = adapter_class.__new__(adapter_class)
        adapter.schema = "public"
        assert adapter.unlisted_objects_in_database(server) == ["sales.invoices"]
        assert ("pg_depend" in server.statements[-1]) is asks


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
