from __future__ import annotations

import os
import sqlite3
import tempfile
from contextlib import ExitStack, closing, contextmanager
from decimal import Decimal
from itertools import product
from pathlib import Path

import pytest

from benchbox.core.query_catalog_base import QuerySkippedError
from benchbox.core.read_primitives.benchmark import ReadPrimitivesBenchmark
from benchbox.core.read_primitives.simplification import PROBES
from benchbox.platforms.clickhouse._dependencies import import_chdb_session
from tests.utilities.optional_engines import chdb_skip_reason

pytestmark = [pytest.mark.integration, pytest.mark.slow]

_DDL = (
    "CREATE TABLE lineitem (fixture_id INTEGER, l_orderkey INTEGER, l_partkey INTEGER, l_suppkey INTEGER, "
    "l_quantity DECIMAL(15,2), l_discount DECIMAL(15,2), l_tax DECIMAL(15,2))"
)


def _rows():
    keys = [(25, 25, 25), (1, 25, 26), (1, 26, 25), (25, 25, 1), (None, None, None)]
    quantities = [None, 1, 5, 9, 10, 11, 15, 19, 20, 21, 24, 25, 26, 29, 30, 31, 35, 36, 40, 41]
    rates = [None, Decimal("0.03"), Decimal("0.04"), Decimal("0.05"), Decimal("0.06")]
    for index, (quantity, discount, tax) in enumerate(product(quantities, rates, rates)):
        yield (index, *keys[index % len(keys)], quantity, discount, tax)


@contextmanager
def _engine(name, tmp_path):
    with ExitStack() as stack:
        if name == "sqlite":
            db = stack.enter_context(closing(sqlite3.connect(":memory:")))
            db.execute(_DDL)
            db.executemany(
                "INSERT INTO lineitem VALUES (?,?,?,?,?,?,?)",
                (tuple(str(x) if isinstance(x, Decimal) else x for x in row) for row in _rows()),
            )
        elif name == "postgres":
            pgserver = pytest.importorskip("pgserver")
            psycopg = pytest.importorskip("psycopg")
            directory = stack.enter_context(tempfile.TemporaryDirectory(dir="/tmp" if os.name == "posix" else None))
            server = pgserver.get_server(Path(directory), cleanup_mode="stop")
            stack.callback(server.cleanup)
            db = stack.enter_context(psycopg.connect(server.get_uri()))
            db.execute(_DDL)
            with db.cursor() as cursor:
                cursor.executemany("INSERT INTO lineitem VALUES (%s,%s,%s,%s,%s,%s,%s)", _rows())
        else:
            duckdb = pytest.importorskip("duckdb")
            db = stack.enter_context(closing(duckdb.connect(":memory:")))
            db.execute(_DDL)
            db.executemany("INSERT INTO lineitem VALUES (?,?,?,?,?,?,?)", list(_rows()))
            if name != "duckdb":
                path = tmp_path / "lineitem.parquet"
                db.table("lineitem").write_parquet(str(path))
                if name == "datafusion":
                    ctx = pytest.importorskip("datafusion").SessionContext()
                    ctx.register_parquet("lineitem", str(path))
                    yield lambda sql: ctx.sql(sql).to_arrow_table().column(0).to_pylist()
                else:
                    reason = chdb_skip_reason()
                    if reason:
                        pytest.skip(reason)
                    session = stack.enter_context(closing(import_chdb_session().Session()))
                    session.query(f"CREATE TABLE lineitem ENGINE=File(Parquet, '{path}')", "CSV")
                    yield lambda sql: [int(value) for value in str(session.query(sql, "CSV")).splitlines()]
                return
        yield lambda sql: [row[0] for row in db.execute(sql).fetchall()]


@pytest.mark.parametrize("engine", ["duckdb", "sqlite", "postgres", "datafusion", "clickhouse"])
def test_matching_rows_and_counts(engine, tmp_path):
    benchmark = ReadPrimitivesBenchmark()
    references = {p.query_id: p for p in PROBES if p.reference_id is None}
    try:
        with _engine(engine, tmp_path) as execute, _engine("sqlite", tmp_path) as oracle:
            expected = {
                key: sorted(oracle(f"SELECT fixture_id FROM lineitem WHERE {probe.predicate}"))
                for key, probe in references.items()
            }
            for probe in PROBES:
                query = benchmark.get_query(probe.query_id)
                actual = execute(benchmark.translate_query_text(query, engine))
                ids = f"SELECT fixture_id FROM lineitem WHERE {probe.predicate}"
                matched = sorted(execute(benchmark.translate_query_text(ids, engine)))
                target = expected[probe.reference_id or probe.query_id]
                if engine == "clickhouse" and probe.query_id == "optimizer_simplify_null_not_in":
                    with pytest.raises(QuerySkippedError):
                        benchmark.query_manager.get_query(probe.query_id, dialect=engine)
                    assert actual == [len(matched)]
                    assert matched != target, "Reassess ClickHouse NOT IN NULL support"
                    continue
                assert actual == [len(target)], probe.query_id
                assert matched == target, probe.query_id
    except pytest.skip.Exception as exc:
        if os.environ.get("BENCHBOX_REQUIRE_WHERE_LIVE_ENGINES") == "1":
            pytest.fail(f"Missing required {engine} engine: {exc}")
        raise
