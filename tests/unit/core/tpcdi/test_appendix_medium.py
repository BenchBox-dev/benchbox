from __future__ import annotations

import tempfile

import pytest

from benchbox.core.tpcdi import appendix
from benchbox.core.tpcdi.appendix import (
    APPENDIX_FILES,
    load_all_appendix_sql,
    load_appendix_sql,
    stored_sha256,
)
from benchbox.core.tpcdi.benchmark import TPCDIBenchmark
from benchbox.platforms.duckdb import DuckDBAdapter
from tests.unit.core.tpcdi.test_appendix import EXPECTED_STATEMENTS, SHARED_COPY_SHA256

pytestmark = [pytest.mark.unit, pytest.mark.medium]


def test_loading_leaves_the_stored_files_untouched():
    before = {name: appendix.appendix_path(name).read_bytes() for name in APPENDIX_FILES}
    for platform in ("duckdb", "postgresql", "snowflake"):
        load_all_appendix_sql(platform)
    after = {name: appendix.appendix_path(name).read_bytes() for name in APPENDIX_FILES}
    assert before == after
    assert {name: stored_sha256(name) for name in APPENDIX_FILES} == SHARED_COPY_SHA256


@pytest.fixture(scope="module")
def schema_connection():
    adapter = DuckDBAdapter(database_path=":memory:")
    connection = adapter.create_connection()
    benchmark = TPCDIBenchmark(scale_factor=3, output_dir=tempfile.mkdtemp(prefix="tpcdi_appendix_bind_"))
    adapter.create_schema(benchmark, connection)
    yield connection
    connection.close()


@pytest.mark.parametrize("name", list(APPENDIX_FILES))
def test_every_statement_binds_against_the_adapter_created_schema_on_duckdb(schema_connection, name: str):
    loaded = load_appendix_sql(name, "duckdb")
    statements = loaded.statements()
    assert len(statements) == EXPECTED_STATEMENTS[name]
    for statement in statements:
        schema_connection.execute(statement)
