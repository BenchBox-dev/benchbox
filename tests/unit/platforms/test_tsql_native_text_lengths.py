from __future__ import annotations

import re
from unittest.mock import MagicMock

import pytest

from benchbox.core.benchmark_registry import get_benchmark_class, list_benchmark_ids
from benchbox.platforms.azure_synapse import AzureSynapseAdapter
from benchbox.platforms.fabric_warehouse import FabricWarehouseAdapter
from benchbox.utils.dialect_utils import translate_ddl

pytestmark = [pytest.mark.unit]

UNSIZED_TEXT = re.compile(r"\b(?:N?VARCHAR|N?CHAR)\b(?!\s*\()")
BENCHMARKS_WITHOUT_TSQL_DDL = {"datavault", "semi_structured", "vector_search"}


@pytest.fixture(params=[AzureSynapseAdapter, FabricWarehouseAdapter], ids=["synapse", "fabric"])
def adapter(request, monkeypatch):
    module = request.param.__module__
    monkeypatch.setattr(f"{module}.pyodbc", MagicMock(Error=type("Error", (Exception,), {})))
    monkeypatch.setattr(f"{module}.check_platform_dependencies", lambda *args, **kwargs: (True, []))
    return request.param(
        server="test.example.net",
        workspace="workspace",
        database="testdb",
        username="admin",
        password="secret",
    )


def native_ddl(adapter, benchmark_id: str) -> list[str]:
    connection = MagicMock()
    adapter.create_schema(get_benchmark_class(benchmark_id)(scale_factor=1.0), connection)
    executed = [call.args[0] for call in connection.cursor.return_value.execute.call_args_list]
    return [statement for statement in executed if "CREATE TABLE" in statement]


@pytest.mark.fast
def test_flightdata_native_tables_have_no_unsized_text_column(adapter) -> None:
    statements = native_ddl(adapter, "flightdata")

    assert statements
    assert not [statement for statement in statements if UNSIZED_TEXT.search(statement)]


@pytest.mark.medium
@pytest.mark.parametrize("benchmark_id", sorted(set(list_benchmark_ids()) - BENCHMARKS_WITHOUT_TSQL_DDL))
def test_no_native_table_has_an_unsized_text_column(adapter, benchmark_id) -> None:
    statements = native_ddl(adapter, benchmark_id)

    assert statements
    assert not [statement for statement in statements if UNSIZED_TEXT.search(statement)]


@pytest.mark.medium
@pytest.mark.parametrize("benchmark_id", sorted(BENCHMARKS_WITHOUT_TSQL_DDL))
def test_benchmarks_left_out_above_create_no_table_at_all(adapter, benchmark_id) -> None:
    connection = MagicMock()

    with pytest.raises(Exception):
        adapter.create_schema(get_benchmark_class(benchmark_id)(scale_factor=1.0), connection)

    assert not [call for call in connection.cursor.return_value.execute.call_args_list if "CREATE TABLE" in str(call)]


@pytest.mark.fast
@pytest.mark.parametrize(
    ("declared", "written"),
    [
        ("VARCHAR", "VARCHAR(8000)"),
        ("CHAR", "VARCHAR(8000)"),
        ("CHARACTER VARYING", "VARCHAR(8000)"),
        ("NVARCHAR", "NVARCHAR(4000)"),
        ("NCHAR", "NVARCHAR(4000)"),
        ("VARCHAR(25)", "VARCHAR(25)"),
        ("CHAR(1)", "CHAR(1)"),
        ("DECIMAL(15, 2)", "NUMERIC(15, 2)"),
    ],
)
def test_only_unsized_text_types_get_a_length(declared, written) -> None:
    [statement] = translate_ddl(f"CREATE TABLE t (c {declared})", "tsql", source_dialect="tsql", identify=False)

    assert statement == f"CREATE TABLE t (c {written})"


@pytest.mark.fast
def test_unsized_casts_inside_a_column_definition_stay_as_written() -> None:
    ddl = "CREATE TABLE t (a VARCHAR, b VARCHAR(30) DEFAULT CAST(1 AS VARCHAR), c AS CAST(a AS CHAR))"

    [statement] = translate_ddl(ddl, "tsql", source_dialect="tsql", identify=False)

    assert statement == ddl.replace("a VARCHAR,", "a VARCHAR(8000),")


@pytest.mark.fast
@pytest.mark.parametrize("target", ["postgres", "duckdb", "redshift", "snowflake", "trino"])
def test_other_targets_keep_unsized_text(target) -> None:
    [statement] = translate_ddl("CREATE TABLE t (a VARCHAR, b CHAR)", target, identify=False)

    assert "8000" not in statement
