from __future__ import annotations

from collections.abc import Callable
from typing import Any

REVENUE = "CAST(trim(substring(value, 22, 17)) AS DECIMAL(15, 2))"
FIN = f"SELECT {REVENUE} AS r, substring(value, 1, 4) AS k FROM FinWire WHERE rectype = 'FIN'"
TARGET = "diag_cast_out"


def diagnose(spark: Any, statement: str, emit: Callable[[dict[str, object]], None]) -> None:
    def run(label: str, sql: str) -> None:
        try:
            rows = spark.sql(sql).collect()
            emit({"kind": "cast_diag", "label": label, "ok": True, "rows": len(rows), "sql": sql[:900]})
        except Exception as error:
            emit({"kind": "cast_diag", "label": label, "ok": False, "error": str(error)[:300], "sql": sql[:900]})

    try:
        plan = str(spark.sql(f"EXPLAIN {statement}").collect()[0][0])
        emit({"kind": "cast_plan", "plan": plan[:12000]})
    except Exception as error:
        emit({"kind": "cast_plan", "error": str(error)[:600]})
    body = statement[statement.index("WITH ") :]
    run("whole-select", body)
    run("create-scratch", f"CREATE TABLE {TARGET} (r DECIMAL(15, 2)) USING delta")
    run("select-filtered", FIN)
    run("insert-filtered", f"INSERT INTO {TARGET} SELECT r FROM ({FIN}) AS f")
    run("insert-cte", f"INSERT INTO {TARGET} WITH f AS ({FIN}) SELECT r FROM f")
    run(
        "insert-cte-self-join",
        f"INSERT INTO {TARGET} WITH f AS ({FIN}) SELECT f.r FROM f JOIN DimDate AS d ON d.CalendarYearID = CAST(f.k AS INT) AND d.DayOfWeekNum = 1",
    )
    run(
        "insert-cte-union-join",
        f"INSERT INTO {TARGET} WITH f AS ({FIN}), c AS (SELECT CAST(CompanyID AS STRING) AS key FROM DimCompany UNION ALL SELECT Name FROM DimCompany) SELECT f.r FROM f JOIN c ON c.key <> f.k LIMIT 5",
    )
    run("insert-try-cast", f"INSERT INTO {TARGET} " + statement_try(body))


def statement_try(body: str) -> str:
    return "SELECT count(*) * 0 FROM (" + body.replace("CAST(", "TRY_CAST(").replace("TRY_TRY_", "TRY_") + ") AS t"
