from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

import pytest

from benchbox.core.tuning.metadata import TuningMetadataManager
from benchbox.platforms.base.validation import DatabaseValidator, SchemaValidator
from benchbox.platforms.snowflake import SnowflakeAdapter
from tests.unit.platforms.test_snowflake_shared_database import (
    DATABASE,
    STAGING_TABLES,
    TPCH_TABLES,
    _admin,
    _Connection,
    _Cursor,
    adapter,
)

pytestmark = [pytest.mark.unit, pytest.mark.medium]


def test_a_reset_keeps_the_tuning_records_of_other_tables(adapter):
    connection = _Connection([("ORDERS",), ("HITS",), ("BENCHBOX_TUNING_METADATA",)])
    with _admin(adapter, connection):
        adapter.reset_database_in_place(database=DATABASE, schema="PUBLIC")

    assert not any(statement.startswith("TRUNCATE") for statement in connection.statements)
    retirement = TuningMetadataManager(adapter).forget_tunings_statements(
        f"{DATABASE}.PUBLIC.BENCHBOX_TUNING_METADATA", adapter._tables_to_reset(), {"hits"}
    )
    assert connection.statements[-len(retirement) :] == retirement


def test_a_marker_in_another_schema_does_not_allow_a_reset(adapter):
    schemas = {"BENCH": ["BENCHBOX_DATABASE_MARKER"], "PUBLIC": ["ORDERS", "CUSTOMER"]}

    class _TwoSchemas(_Connection):
        def cursor(self) -> _Cursor:
            cursor = super().cursor()

            def fetchall() -> list[Any]:
                in_schema = "CURRENT_SCHEMA()" in cursor.statements[-1]
                return [(name, name) for key in schemas if key == "PUBLIC" or not in_schema for name in schemas[key]]

            cursor.fetchall = fetchall
            return cursor

    adapter.create_connection = Mock(return_value=_TwoSchemas())
    reset = _Connection()

    with _admin(adapter, reset), pytest.raises(RuntimeError, match="no BenchBox marker"):
        adapter._remove_database(False, "", database=DATABASE, schema="PUBLIC")

    assert reset.statements == []


@pytest.mark.parametrize("marked", [False, True])
def test_a_reset_without_force_needs_the_marker(adapter, marked):
    names = ["ORDERS", "CUSTOMER", "BENCHBOX_TUNING_METADATA", *(["BENCHBOX_DATABASE_MARKER"] if marked else [])]
    adapter.create_connection = Mock(return_value=_Connection([(name,) for name in names]))
    connection = _Connection()

    with _admin(adapter, connection):
        if marked:
            adapter._remove_database(False, "", database=DATABASE, schema="PUBLIC")
        else:
            with pytest.raises(RuntimeError, match="no BenchBox marker"):
                adapter._remove_database(False, "", database=DATABASE, schema="PUBLIC")

    assert bool(connection.statements) is marked


def test_a_new_database_is_created_before_it_is_marked(adapter):
    connection = _Connection([])

    adapter.write_database_marker(connection)

    marker = next(i for i, sql in enumerate(connection.statements) if "benchbox_database_marker" in sql.lower())
    assert f"CREATE DATABASE IF NOT EXISTS {DATABASE}" in connection.statements[:marker]
    assert "CREATE SCHEMA IF NOT EXISTS PUBLIC" in connection.statements[:marker]
