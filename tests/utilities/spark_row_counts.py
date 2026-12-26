from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any


def answer_row_counts(counts: Mapping[str, int]) -> Callable[..., dict[str, Any]]:
    def execute_query(connection: Any, query: str, query_id: str, **kwargs: Any) -> dict[str, Any]:
        table = query_id.removeprefix("external-count-")
        return {"status": "SUCCESS", "results": [{"row_count": counts[table]}] if table in counts else []}

    return execute_query


def livy_sql_output(columns: list[str], rows: list[list[Any]]) -> dict[str, Any]:
    fields = [{"name": name, "type": "string", "nullable": True, "metadata": {}} for name in columns]
    return {
        "status": "ok",
        "execution_count": 0,
        "data": {"application/json": {"schema": {"type": "struct", "fields": fields}, "data": rows}},
    }


def answer_livy_row_counts(counts: Mapping[str, int]) -> Callable[..., dict[str, Any]]:
    def execute_statement(code: str, kind: str = "sql") -> dict[str, Any]:
        table = code.rsplit(" ", 1)[-1]
        if code.startswith("SELECT COUNT(*)"):
            return livy_sql_output(["row_count"], [[counts[table]]])
        return livy_sql_output([], [])

    return execute_statement
