from __future__ import annotations

import importlib
from typing import Any

import pytest

from benchbox.core.loaded_data import sql_money_type

pytestmark = [pytest.mark.unit, pytest.mark.medium]

IN_SCHEMA = (
    "SELECT COLUMN_NAME, DATA_TYPE FROM INFORMATION_SCHEMA.COLUMNS "
    "WHERE LOWER(TABLE_SCHEMA) = LOWER('{schema}') AND LOWER(TABLE_NAME) = LOWER('sales')"
)
ENGINES = [
    ("clickhouse_server", "ClickHouseServerAdapter", {}, "DESCRIBE TABLE sales", "Decimal(15, 2)", "Float64"),
    ("databricks.adapter", "DatabricksAdapter", {}, "DESCRIBE TABLE sales", "decimal(15,2)", "double"),
    ("questdb", "QuestDBAdapter", {}, 'SHOW COLUMNS FROM "sales"', "DECIMAL(15,2)", "DOUBLE"),
    ("sqlite", "SQLiteAdapter", {}, "SELECT name, type FROM pragma_table_info('sales')", "DECIMAL(15,2)", "REAL"),
    ("snowflake", "SnowflakeAdapter", {}, "DESCRIBE TABLE sales", "NUMBER(15,2)", "FLOAT"),
    ("trino", "TrinoAdapter", {}, "DESCRIBE sales", "decimal(15,2)", "double"),
    ("starburst", "StarburstAdapter", {}, "DESCRIBE sales", "decimal(15,2)", "double"),
    ("presto", "PrestoAdapter", {}, "DESCRIBE sales", "decimal(15,2)", "double"),
    ("starrocks.adapter", "StarRocksAdapter", {}, "DESCRIBE `sales`", "decimal(15,2)", "double"),
    ("doris", "DorisAdapter", {}, "DESCRIBE `sales`", "decimal(15,2)", "double"),
    ("singlestore", "SingleStoreAdapter", {}, "DESCRIBE `sales`", "decimal(15,2)", "double"),
    ("databend.adapter", "DatabendAdapter", {}, "DESCRIBE TABLE sales", "DECIMAL(15, 2)", "DOUBLE"),
    ("gizmosql", "GizmoSQLAdapter", {}, "DESCRIBE sales", "DECIMAL(15,2)", "DOUBLE"),
    ("hardcharger", "HardchargerAdapter", {}, "DESCRIBE sales", "DECIMAL(15,2)", "DOUBLE"),
    ("motherduck", "MotherDuckAdapter", {}, "DESCRIBE sales", "DECIMAL(15,2)", "DOUBLE"),
    ("firebolt", "FireboltAdapter", {}, IN_SCHEMA.format(schema="public"), "numeric(15, 2)", "double precision"),
    ("athena", "AthenaAdapter", {"database": "lake"}, IN_SCHEMA.format(schema="lake"), "decimal(15,2)", "double"),
    ("azure_synapse", "AzureSynapseAdapter", {"schema": "dbo"}, IN_SCHEMA.format(schema="dbo"), "decimal", "float"),
    (
        "fabric_warehouse",
        "FabricWarehouseAdapter",
        {"schema": "o'k"},
        IN_SCHEMA.format(schema="o''k"),
        "decimal",
        "float",
    ),
    (
        "fabric_lakehouse",
        "FabricLakehouseAdapter",
        {"schema": "dbo"},
        IN_SCHEMA.format(schema="dbo"),
        "decimal",
        "float",
    ),
    (
        "redshift",
        "RedshiftAdapter",
        {"schema": "public", "table_mode": "native"},
        IN_SCHEMA.format(schema="public"),
        "numeric",
        "double precision",
    ),
]


class Sales:
    def get_schema(self) -> dict[str, Any]:
        return {"sales": {"columns": [{"name": "price", "type": "DECIMAL(15,2)"}]}}


class Catalogue:
    def __init__(self, sql: str, stored: str | None) -> None:
        self._sql = sql
        self._stored = stored

    def execute(self, sql: str) -> None:
        if self._stored is None:
            raise RuntimeError("the catalogue is not available")
        assert sql == self._sql

    def fetchall(self) -> list[tuple[str, ...]]:
        assert self._stored is not None
        return [("ID", "bigint", "NO"), ("PRICE", self._stored, "YES")]


class Connection:
    def __init__(self, sql: str, stored: str | None) -> None:
        self._catalogue = Catalogue(sql, stored)

    def cursor(self) -> Catalogue:
        return self._catalogue


class DatabendConnection:
    def __init__(self, sql: str, stored: str | None) -> None:
        self._catalogue = Catalogue(sql, stored)

    def query_iter(self, sql: str) -> list[tuple[str, ...]]:
        self._catalogue.execute(sql)
        return self._catalogue.fetchall()


@pytest.mark.parametrize(
    ("module", "adapter_class", "settings", "sql", "exact", "floating"), ENGINES, ids=[row[1] for row in ENGINES]
)
def test_the_label_reports_the_stored_type_and_a_failed_lookup_stays_unknown(
    module: str, adapter_class: str, settings: dict[str, str], sql: str, exact: str, floating: str
) -> None:
    adapter = object.__new__(getattr(importlib.import_module(f"benchbox.platforms.{module}"), adapter_class))
    for name, value in settings.items():
        setattr(adapter, name, value)
    connect = DatabendConnection if adapter_class == "DatabendAdapter" else Connection

    labels = {
        stored: sql_money_type(Sales(), "tpch", connect(sql, stored), {"sales": 1}, adapter.loaded_column_types)
        for stored in (exact, floating, "varchar", None)
    }

    assert labels == {exact: "decimal", floating: "float", "varchar": "unknown", None: "unknown"}


@pytest.mark.parametrize(
    ("module", "adapter_class", "settings"), [row[:3] for row in ENGINES], ids=[row[1] for row in ENGINES]
)
def test_a_name_that_is_not_an_identifier_is_never_sent_to_the_engine(
    module: str, adapter_class: str, settings: dict[str, str]
) -> None:
    from benchbox.platforms.base.data_loading import DataLoadingError

    adapter = object.__new__(getattr(importlib.import_module(f"benchbox.platforms.{module}"), adapter_class))
    for name, value in settings.items():
        setattr(adapter, name, value)
    connect = DatabendConnection if adapter_class == "DatabendAdapter" else Connection
    with pytest.raises(DataLoadingError, match="table name"):
        adapter.loaded_column_types(connect("", "double"), "sales; DROP TABLE sales")
