from __future__ import annotations

from collections.abc import Callable
from typing import Any

RESTORE_TABLE = "update_ops_orders"
SAVED_ROWS_TABLE = "update_ops_orders_pre_write"


class SavedRows:
    def __init__(
        self,
        key_span: int,
        fetch: Callable[[str], list[tuple[Any, ...]]],
        run: Callable[[str], None],
        clear: Callable[[str], None],
    ) -> None:
        self._fetch = fetch
        self._run = run
        self._clear = clear
        if fetch(f"SELECT COUNT(*) FROM {SAVED_ROWS_TABLE}")[0][0]:
            raise RuntimeError(
                f"{SAVED_ROWS_TABLE} is not empty, so an earlier restore did not finish. "
                f"Run reset() to rebuild the staging tables."
            )
        first = fetch(f"SELECT MIN(o_orderkey) FROM {RESTORE_TABLE}")
        if not first or first[0][0] is None:
            raise RuntimeError(f"No rows to save: {RESTORE_TABLE} is empty")
        first_key = int(first[0][0])
        self._key_filter = f"o_orderkey BETWEEN {first_key} AND {first_key + key_span}"
        try:
            run(f"INSERT INTO {SAVED_ROWS_TABLE} SELECT * FROM {RESTORE_TABLE} WHERE {self._key_filter}")
            self._original = self._rows(RESTORE_TABLE)
            if not self._original or self._rows(SAVED_ROWS_TABLE) != self._original:
                raise RuntimeError(f"{SAVED_ROWS_TABLE} does not hold an exact copy of the rows the write will change")
        except Exception:
            clear(SAVED_ROWS_TABLE)
            raise

    def _rows(self, table: str) -> list[tuple[Any, ...]]:
        return self._fetch(f"SELECT * FROM {table} WHERE {self._key_filter} ORDER BY o_orderkey")

    def restore(self) -> None:
        if self._rows(RESTORE_TABLE) != self._original:
            self._copy_back()
        self._clear(SAVED_ROWS_TABLE)

    def _copy_back(self) -> None:
        if self._rows(SAVED_ROWS_TABLE) != self._original:
            raise RuntimeError(f"{SAVED_ROWS_TABLE} no longer matches the rows read before the write")
        self._run(f"DELETE FROM {RESTORE_TABLE} WHERE {self._key_filter}")
        self._run(f"INSERT INTO {RESTORE_TABLE} SELECT * FROM {SAVED_ROWS_TABLE} WHERE {self._key_filter}")
        if self._rows(RESTORE_TABLE) != self._original:
            raise RuntimeError(
                f"{RESTORE_TABLE} rows with {self._key_filter} differ from their values before the write"
            )
