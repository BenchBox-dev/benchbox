from __future__ import annotations

from typing import Any, Callable

Executor = Callable[[str], tuple[list[tuple[str, str]], list[tuple[Any, ...]]]]


def cursor_executor(connection: Any) -> Executor:
    def execute(sql: str) -> tuple[list[tuple[str, str]], list[tuple[Any, ...]]]:
        cursor = connection.execute(sql)
        return [(str(column[0]), str(column[1])) for column in cursor.description], cursor.fetchall()

    return execute
