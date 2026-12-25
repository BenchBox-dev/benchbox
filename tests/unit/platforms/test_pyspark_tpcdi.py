from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest

from benchbox.core.run_service import RunRefusedError
from benchbox.core.tpcdi.etl.render import render_sql
from benchbox.core.tpcdi.platform_profile import profile_for
from benchbox.core.tpcdi.run_gate import tpcdi_runtime
from benchbox.platforms.pyspark_tpcdi import PySparkTPCDIHooks

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.tpcdi]


class Session:
    def __init__(self) -> None:
        self.statements: list[str] = []
        self.running = 0
        self.most_running = 0
        self._count = threading.Lock()

    def sql(self, statement: str) -> Any:
        with self._count:
            self.statements.append(statement)
            self.running += 1
            self.most_running = max(self.most_running, self.running)
        time.sleep(0.02)
        with self._count:
            self.running -= 1
        rows = [(1,)] if statement.startswith("DESCRIBE HISTORY") else []
        return SimpleNamespace(collect=lambda: rows)


def hooks() -> PySparkTPCDIHooks:
    return PySparkTPCDIHooks(adapter=None)


def test_publication_replaces_each_table_after_the_ones_it_references_and_appends_messages() -> None:
    session = Session()

    hooks().publish(
        session, {"factwatches": "fw_new", "dimessages": "m_new", "dimcustomer": "c_new", "dimtrade": "t_new"}
    )

    written = [statement for statement in session.statements if not statement.startswith("DESCRIBE HISTORY")]
    assert written[:4] == [
        "CREATE OR REPLACE TABLE dimcustomer USING delta AS SELECT * FROM c_new",
        "CREATE OR REPLACE TABLE dimtrade USING delta AS SELECT * FROM t_new",
        "CREATE OR REPLACE TABLE factwatches USING delta AS SELECT * FROM fw_new",
        "INSERT INTO dimessages SELECT * FROM m_new",
    ]


def test_two_writers_never_append_to_dimessages_at_once() -> None:
    session = Session()
    engine = hooks()
    threads = [
        threading.Thread(
            target=engine.execute, args=(session, "/* note */ insert into DImessages select * from DImessages")
        )
        for _ in range(4)
    ]

    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(session.statements) == 4
    assert session.most_running == 1


def test_named_parameters_are_bound_outside_string_literals_only() -> None:
    session = Session()

    hooks().execute(session, "SELECT ':batch_id', :batch_id, :name", {"batch_id": 2, "name": "O'Brien\\"})

    assert session.statements == ["SELECT ':batch_id', 2, 'O\\'Brien\\\\'"]


def test_a_time_cast_inside_an_insert_with_a_cte_compares_as_text() -> None:
    (statement,) = render_sql(
        "INSERT INTO x (a) WITH h AS (SELECT ts FROM r) SELECT h.ts FROM h JOIN d ON d.v = CAST(h.ts AS TIME)",
        profile_for("pyspark"),
    )

    assert "DATE_FORMAT(h.ts, 'HH:mm:ss')" in statement


def test_a_table_format_that_cannot_replace_a_table_is_refused() -> None:
    adapter = SimpleNamespace(table_format="parquet")
    adapter.tpcdi_hooks = lambda: PySparkTPCDIHooks(adapter)

    with pytest.raises(RunRefusedError, match="table_format=delta"):
        tpcdi_runtime(adapter)
