from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

import polars as pl

from benchbox.core.tpcdi.schema import CORE_TABLES

MESSAGES_TABLE = "DImessages"
AUDIT_TABLE = "Audit"
DELTA_TABLES = tuple(name for name in CORE_TABLES if name not in (MESSAGES_TABLE, AUDIT_TABLE))


def delta_frame(frame: pl.DataFrame) -> pl.DataFrame:
    times = [name for name, dtype in frame.schema.items() if dtype == pl.Time]
    return frame.with_columns([pl.col(name).cast(pl.String) for name in times]) if times else frame


class DeltaWarehouse:
    def __init__(self, root: Path) -> None:
        self.root = root

    def path(self, table: str) -> Path:
        return self.root / table

    def write(self, table: str, frame: pl.DataFrame, *, append: bool = False) -> None:
        delta_frame(frame).write_delta(str(self.path(table)), mode="append" if append else "overwrite")

    def initialize(self, tables: Mapping[str, pl.DataFrame]) -> None:
        for table in DELTA_TABLES:
            self.write(table, tables[table])

    def commit(self, tables: Mapping[str, pl.DataFrame], pending: Mapping[str, pl.DataFrame | None]) -> None:
        for table in DELTA_TABLES:
            if table not in pending:
                continue
            added = pending[table]
            if added is None:
                self.write(table, tables[table])
            else:
                self.write(table, added, append=True)

    def commit_all(self, tables: Mapping[str, pl.DataFrame]) -> None:
        for table in DELTA_TABLES:
            self.write(table, tables[table])
