from __future__ import annotations

import pytest

from benchbox.core.equivalence.builders.base import _load_duckdb_cell
from benchbox.core.equivalence.builders.tpcds import required_tpcds_tables
from benchbox.core.expected_results.loader import _find_tpcds_answers_dir
from benchbox.core.qualification.execution import cursor_executor
from benchbox.core.results.query_status import (
    QUALIFICATION_ERROR_STATUS as ERROR,
    QUALIFICATION_FAILED_STATUS as FAILED,
    QUALIFICATION_PASSED_STATUS as PASSED,
)
from benchbox.core.tpcds.qualification.library import qualify_tpcds
from benchbox.core.tpch.qualification import qualify_tpch

pytestmark = [pytest.mark.integration, pytest.mark.slow, pytest.mark.resource_heavy]

DATABASE = {"name": "qualification", "scale_factor": 1.0}
IDENTITY = {"platform": "duckdb"}


@pytest.fixture(scope="module")
def tpcds_connection(tmp_path_factory):
    from benchbox.core.tpcds.schema.registry import TABLES
    from benchbox.tpcds import TPCDS

    directory = tmp_path_factory.mktemp("tpcds_sf1")
    benchmark = TPCDS(scale_factor=1.0, output_dir=directory, compress_data=False)
    benchmark.generate_data()
    connection = _load_duckdb_cell(
        benchmark, directory, required_tpcds_tables(directory, [t.name for t in TABLES]), label="TPC-DS qualification"
    )
    yield connection
    connection.close()


@pytest.fixture(scope="module")
def tpch_connection(tmp_path_factory):
    from benchbox.core.tpch.schema import TABLES
    from benchbox.tpch import TPCH

    directory = tmp_path_factory.mktemp("tpch_sf1")
    benchmark = TPCH(scale_factor=1.0, output_dir=directory, compress_data=False)
    benchmark.generate_data()
    connection = _load_duckdb_cell(benchmark, directory, [t.name for t in TABLES], label="TPC-H qualification")
    yield connection
    connection.close()


def _truncating(execute):
    def run(sql):
        return execute(f"SELECT * FROM ({sql.rstrip().rstrip(';')}) AS broken LIMIT 1")

    return run


def test_tpcds_qualifies_all_statements(tpcds_connection):
    receipt = qualify_tpcds(cursor_executor(tpcds_connection), _find_tpcds_answers_dir(), "duckdb", DATABASE, IDENTITY)
    failing = [(e.statement, e.verdict, e.detail) for e in receipt.statements if e.verdict in {"mismatch", "error"}]
    assert not failing
    assert receipt.status == PASSED
    assert len(receipt.statements) == 103
    assert receipt.identity["dialect"] == "duckdb"
    from benchbox.utils.datagen_backend import resolve_effective_backend

    expected = "benchbox-datagen" if resolve_effective_backend(None, "tpcds") == "native" else "legacy"
    assert receipt.generator["backend"] == expected


def test_tpcds_broken_translation_fails_receipt(tpcds_connection):
    receipt = qualify_tpcds(
        _truncating(cursor_executor(tpcds_connection)), _find_tpcds_answers_dir(), "duckdb", DATABASE, IDENTITY
    )
    assert receipt.status in {FAILED, ERROR}
    assert receipt.totals["mismatch"] + receipt.totals["error"] > 0


def test_tpch_qualifies_all_statements(tpch_connection):
    receipt = qualify_tpch(cursor_executor(tpch_connection), "duckdb", DATABASE, IDENTITY)
    failing = [(e.statement, e.verdict, e.detail) for e in receipt.statements if e.verdict != "match"]
    assert not failing
    assert receipt.status == PASSED
    assert len(receipt.statements) == 22


def test_tpch_broken_translation_fails_receipt(tpch_connection):
    receipt = qualify_tpch(_truncating(cursor_executor(tpch_connection)), "duckdb", DATABASE, IDENTITY)
    assert receipt.status == FAILED
