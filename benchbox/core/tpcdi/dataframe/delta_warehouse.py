from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

import pyarrow as pa
import pyarrow.compute as pc

from benchbox.core.tpcdi.schema import CORE_TABLES

MESSAGES_TABLE = "DImessages"
AUDIT_TABLE = "Audit"
DELTA_TABLES = tuple(name for name in CORE_TABLES if name not in (MESSAGES_TABLE, AUDIT_TABLE))


def delta_table(data: pa.Table) -> pa.Table:
    for index, field in enumerate(data.schema):
        if pa.types.is_time(field.type):
            data = data.set_column(index, field.name, pc.cast(data.column(index), pa.large_string()))
    return data


class DeltaWarehouse:
    def __init__(self, root: Path) -> None:
        self.root = root

    def path(self, table: str) -> Path:
        return self.root / table

    def write(self, table: str, data: pa.Table, *, append: bool = False) -> None:
        from deltalake import write_deltalake

        write_deltalake(str(self.path(table)), delta_table(data), mode="append" if append else "overwrite")

    def initialize(self, tables: Mapping[str, pa.Table]) -> None:
        for table in DELTA_TABLES:
            self.write(table, tables[table])

    def commit(self, tables: Mapping[str, pa.Table], pending: Mapping[str, pa.Table | None]) -> None:
        for table in DELTA_TABLES:
            if table not in pending:
                continue
            added = pending[table]
            if added is None:
                self.write(table, tables[table])
            else:
                self.write(table, added, append=True)

    def commit_all(self, tables: Mapping[str, pa.Table]) -> None:
        for table in DELTA_TABLES:
            self.write(table, tables[table])
