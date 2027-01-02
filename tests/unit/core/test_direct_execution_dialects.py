from __future__ import annotations

from typing import Any

import pytest

from benchbox import H2ODB, SSB, AMPLab, ClickBench, CoffeeShop, DataVault
from tests.utilities.paths import REPO_ROOT

pytestmark = [pytest.mark.unit, pytest.mark.fast]

CONTRACT = REPO_ROOT / "docs" / "reference" / "direct-execution-dialects.md"
RAW_SQL_BENCHMARKS = [DataVault, CoffeeShop, ClickBench, SSB, AMPLab, H2ODB]


class RecordingConnection:
    dialect = "sqlite"

    def __init__(self) -> None:
        self.statements: list[str] = []

    def cursor(self) -> RecordingConnection:
        return self

    def execute(self, sql: str) -> Any:
        self.statements.append(sql)
        return self

    def fetchall(self, _cursor: Any = None) -> list[tuple[int]]:
        return [(1,)]


@pytest.fixture(params=RAW_SQL_BENCHMARKS, ids=lambda benchmark_class: benchmark_class.__name__)
def raw_benchmark(request: pytest.FixtureRequest, tmp_path) -> Any:
    return request.param(scale_factor=0.01, output_dir=tmp_path)._impl


def test_execute_query_sends_the_source_sql_and_get_queries_translates_it(raw_benchmark) -> None:
    source = raw_benchmark.get_queries()
    translated = raw_benchmark.get_queries(dialect="sqlite")
    connection = RecordingConnection()

    for query_id in source:
        raw_benchmark.execute_query(query_id, connection)

    assert connection.statements == list(source.values())
    assert connection.statements != [translated[query_id] for query_id in source]


def test_run_query_sends_the_source_sql(raw_benchmark) -> None:
    query_id, source = next(iter(raw_benchmark.get_queries().items()))
    connection = RecordingConnection()

    result = raw_benchmark.run_query(query_id, connection, fetch_results=True)

    assert connection.statements == [source] == [result["query_text"]]


def test_the_contract_states_raw_sql_for_each_class(raw_benchmark) -> None:
    rows = [
        line
        for line in CONTRACT.read_text(encoding="utf-8").splitlines()
        if line.startswith(f"| `{type(raw_benchmark).__name__}`")
    ]

    assert len(rows) == 1
    assert "`execute_query`" in rows[0]
    assert "| Raw |" in rows[0]
