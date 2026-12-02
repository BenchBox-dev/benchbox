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

pytestmark = [pytest.mark.unit, pytest.mark.medium]

SHARED_COPY_SHA256 = {
    "audit": "32eb0f55a08b8cf5a906d4aff563539d42c873c72d6dc662798218b2bc3107fc",
    "validation": "9ee9ef8144c7f53bb6fb0d4ac489dda2379e7aa1b8e24d7a12df1539b7f86c02",
    "visibility_1": "209454549598d8147a2a0eb9ced8bd86eb3548f32fc90c1765975b0076e8bde7",
    "visibility_2": "a22645d5c9d2095d8d77549db3e7ecbc8d5d5417e8f0973fbd92150347ea894a",
}
EXPECTED_STATEMENTS = {"audit": 1, "validation": 2, "visibility_1": 1, "visibility_2": 1}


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
