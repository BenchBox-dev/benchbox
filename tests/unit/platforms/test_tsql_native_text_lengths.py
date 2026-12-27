from __future__ import annotations

import re
from types import SimpleNamespace

import pytest

from benchbox.utils.dialect_utils import translate_ddl
from tests.unit.platforms._tsql_native_ddl import UNSIZED_TEXT, native_ddl, on_both_platforms

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@on_both_platforms
def test_flightdata_native_tables_have_no_unsized_text_column(adapter_class, monkeypatch) -> None:
    statements = native_ddl(adapter_class, "flightdata", monkeypatch)

    assert statements
    assert not [statement for statement in statements if UNSIZED_TEXT.search(statement)]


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


def test_unsized_casts_inside_a_column_definition_stay_as_written() -> None:
    ddl = "CREATE TABLE t (a VARCHAR, b VARCHAR(30) DEFAULT CAST(1 AS VARCHAR), c AS CAST(a AS CHAR))"

    [statement] = translate_ddl(ddl, "tsql", source_dialect="tsql", identify=False)

    assert statement == ddl.replace("a VARCHAR,", "a VARCHAR(8000),")


@on_both_platforms
def test_national_text_stays_national_through_the_default_source_dialect(adapter_class, monkeypatch) -> None:
    ddl = "CREATE TABLE t (a VARCHAR, b NVARCHAR, c NCHAR, d NVARCHAR(12), e NCHAR(3), f VARCHAR(5));"
    benchmark = SimpleNamespace(get_create_tables_sql=lambda **_: ddl, get_schema=dict)

    [statement] = native_ddl(adapter_class, benchmark, monkeypatch)

    assert re.findall(r"\[(\w)\] (\w+\(\d+\))", statement) == [
        ("a", "VARCHAR(8000)"),
        ("b", "NVARCHAR(4000)"),
        ("c", "NVARCHAR(4000)"),
        ("d", "NVARCHAR(12)"),
        ("e", "NCHAR(3)"),
        ("f", "VARCHAR(5)"),
    ]


@pytest.mark.parametrize("target", ["postgres", "duckdb", "redshift", "snowflake", "trino"])
def test_other_targets_keep_unsized_text(target) -> None:
    [statement] = translate_ddl("CREATE TABLE t (a VARCHAR, b CHAR)", target, identify=False)

    assert "8000" not in statement
