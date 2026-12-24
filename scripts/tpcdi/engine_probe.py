#!/usr/bin/env python3
from __future__ import annotations

import importlib.util
import sys
import tempfile
from pathlib import Path

import pyarrow as pa

from benchbox.core.tpcdi.platform_profile import profile_for
from benchbox.core.tpcdi.schema import TABLES, _translate_create_table

SPEC = importlib.util.spec_from_file_location(
    "reader_tests", Path(__file__).parents[2] / "tests/integration/core/test_tpcdi_concurrent_reader_visibility.py"
)

STATEMENTS = (
    "CREATE TABLE p (id INT, ts TIMESTAMP, v VARCHAR, f BOOLEAN)",
    "INSERT INTO p VALUES (1, CAST('2020-01-02 03:04:05' AS TIMESTAMP), '1.5', TRUE)",
    "SELECT TRY_CAST('' AS INT), TRY_CAST(v AS DECIMAL(15, 5)) FROM p",
    "SELECT TO_CHAR(ts, 'hh24:mi:ss'), TO_CHAR(ts, 'HH24:MI:SS'), TO_CHAR(ts, 'yyyymmDD') FROM p",
    "SELECT ARRAY_AGG(v ORDER BY id DESC) FROM p",
    "SELECT ARG_MAX(v, id), MAX_BY(v, id) FROM p",
    "SELECT LAST_VALUE(v) IGNORE NULLS OVER (PARTITION BY id ORDER BY ts ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) FROM p",
    "SELECT SUM(id) OVER (ORDER BY ts RANGE BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) FROM p",
    "SELECT * EXCLUDE (v) FROM p",
    "SELECT id FROM p QUALIFY ROW_NUMBER() OVER (ORDER BY id) = 1",
    "SELECT CHARINDEX('.', v), POSITION('.' IN v), REGEXP_EXTRACT(v, '[0-9]+') FROM p",
    "CREATE OR REPLACE TABLE p2 AS SELECT * FROM p",
    "UPDATE p SET v = s.v FROM (SELECT id, v FROM p2) AS s WHERE p.id = s.id",
    "DELETE FROM p WHERE id IN (SELECT id FROM p2)",
    "BEGIN",
    "INSERT INTO p SELECT * FROM p2",
    "ROLLBACK",
    "SELECT COUNT(*) FROM p",
    "DROP TABLE p",
    "DROP TABLE p2",
)


def attempt(label: str, call) -> None:
    try:
        result = call()
        print("OK  ", label, "" if result is None else repr(result)[:200], flush=True)
    except Exception as error:
        print("FAIL", label, "::", " ".join(str(error).split())[:400], flush=True)


def main(platform: str) -> int:
    tests = importlib.util.module_from_spec(SPEC)
    sys.modules[SPEC.name] = tests
    SPEC.loader.exec_module(tests)
    hooks, connection = getattr(tests, f"{platform}_engine")()
    hooks.prepare_session(connection)
    session = hooks.writer_session(connection)

    def run(sql: str):
        cursor = hooks.execute(session, sql)
        return cursor.fetchall() if sql.startswith("SELECT") else None

    for statement in STATEMENTS:
        attempt(statement, lambda statement=statement: run(statement))
    profile = profile_for(platform)
    for name in TABLES:
        ddl = _translate_create_table(name, profile.dialect, profile)
        attempt(f"ddl {name}", lambda ddl=ddl: run(ddl))

    class Spec:
        columns = (("a", "INTEGER"), ("b", "TIME"), ("c", "VARCHAR"))
        filename = True
        delimiter = "|"
        quote = None
        header = False
        null_string = None
        parameter = "probe"

    with tempfile.TemporaryDirectory() as scratch:
        path = Path(scratch) / "probe.txt"
        path.write_text('1|10:11:12|a"b\n2||\n3\n', encoding="utf-8")
        attempt("load_files", lambda: hooks.load_files(session, "probe_files", Spec(), [str(path)]))
        attempt("load_files rows", lambda: run("SELECT * FROM probe_files ORDER BY a"))
    table = pa.table({"x": ["1", None], "y": ["a", "b"]})
    attempt("load_arrow", lambda: hooks.load_arrow(session, "probe_arrow", table))
    attempt("load_arrow rows", lambda: run("SELECT * FROM probe_arrow ORDER BY x"))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
