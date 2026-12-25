from __future__ import annotations

import re
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from benchbox.core.tpcdi.database_hooks import FILENAME_COLUMN, DatabaseAPIHooks, unwrap
from benchbox.platforms.mysql_wire_tpcdi import sql_literal

if TYPE_CHECKING:
    import pyarrow as pa

    from benchbox.core.tpcdi.etl.ingest_spec import IngestSpec

PLATFORM = "firebolt"
_UPLOAD_TIMEOUT_S = 1800
_PYFORMAT_PARAMETER = re.compile(r"%\((\w+)\)s")
_FIRST_GOOD_RELEASE = (5, 0, 0)
_TESTED_IMAGE = "ghcr.io/firebolt-db/engine@sha256:c1cb63ad18f300de44fccc7258023d4cb42442fca966c2e0fe7d3015ff4d47fe"
_PROBE_TABLE = "benchbox_tpcdi_update_probe"
_UPDATE_PROBE = (
    f"DROP TABLE IF EXISTS {_PROBE_TABLE}",
    f"CREATE TABLE {_PROBE_TABLE} (k INT, v INT)",
    f"INSERT INTO {_PROBE_TABLE} VALUES (1, 0), (2, 0)",
    "BEGIN TRANSACTION",
    f"UPDATE {_PROBE_TABLE} SET v = 1 WHERE k = 1",
    f"UPDATE {_PROBE_TABLE} SET v = 2 WHERE k = 2",
    "COMMIT",
)
_COLUMN_TYPES = {"SMALLINT": "INTEGER", "TIME": "TEXT", "VARCHAR": "TEXT"}


class FireboltTPCDIHooks(DatabaseAPIHooks):
    platform = PLATFORM
    text_type = "TEXT"

    def __init__(self, adapter: Any) -> None:
        super().__init__(adapter)
        self._transactions: dict[int, Any] = {}

    def prepare_session(self, connection: Any) -> None:
        from benchbox.core.run_service import RunRefusedError

        found = str(self.execute(connection, "SELECT version()").fetchone()[0])
        release = tuple(int(part) for part in found.split("-")[0].split("."))
        remedy = f"Start the tested server with FIREBOLT_IMAGE={_TESTED_IMAGE} for docker/firebolt/docker-compose.yml."
        if release < _FIRST_GOOD_RELEASE:
            raise RunRefusedError(f"TPC-DI on Firebolt needs server version 5.0.0 or newer; found {found}. {remedy}")
        for statement in _UPDATE_PROBE:
            self.execute(connection, statement)
        rows = self.execute(connection, f"SELECT k, v FROM {_PROBE_TABLE} ORDER BY k, v").fetchall()
        self.execute(connection, f"DROP TABLE {_PROBE_TABLE}")
        if [tuple(row) for row in rows] != [(1, 1), (2, 2)]:
            raise RunRefusedError(
                f"TPC-DI is refused on Firebolt {found}: two UPDATE statements on one table in one transaction "
                f"returned {[tuple(row) for row in rows]} instead of [(1, 1), (2, 2)]. {remedy}"
            )

    def open_visibility_connection(self, connection: Any) -> Any:
        adapter: Any = self._adapter
        return adapter.open_session(adapter.database)

    def execute(self, connection: Any, sql: str, parameters: Mapping[str, Any] | None = None) -> Any:
        raw = unwrap(connection)
        keyword = sql.lstrip()[:8].upper()
        if keyword.startswith("BEGIN"):
            adapter: Any = self._adapter
            self._transactions[id(raw)] = adapter.open_session(adapter.database, autocommit=False)
            return raw.cursor()
        if keyword.startswith(("COMMIT", "ROLLBACK")) and id(raw) in self._transactions:
            session = self._transactions.pop(id(raw))
            try:
                session.commit() if keyword.startswith("COMMIT") else session.rollback()
            finally:
                session.close()
            return raw.cursor()
        cursor = self._transactions.get(id(raw), raw).cursor()
        if parameters:
            sql = _PYFORMAT_PARAMETER.sub(lambda match: sql_literal(parameters[match[1]]), sql)
        cursor.execute(sql)
        return cursor

    def load_files(self, connection: Any, relation: str, spec: IngestSpec, paths: Sequence[str]) -> None:
        if not paths:
            raise FileNotFoundError(f"No input matches {spec.parameter}")
        columns = [(name.lower(), _column_type(sql_type)) for name, sql_type in spec.columns]
        filename = [(FILENAME_COLUMN, self.text_type)] if spec.filename else []
        self.create_staging_table(connection, relation, [*columns, *filename])
        casts = [f"CAST(c{position} AS {column_type})" for position, (_, column_type) in enumerate(columns)]
        with tempfile.TemporaryDirectory() as scratch:
            parquet = Path(scratch) / "source.parquet"
            for path in paths:
                _write_text_parquet(Path(path), parquet, spec, len(columns))
                tagged = [*casts, sql_literal(path)] if spec.filename else casts
                self._upload(
                    f"INSERT INTO {relation} SELECT {', '.join(tagged)} FROM READ_PARQUET('upload://source')", parquet
                )

    def load_arrow(self, connection: Any, relation: str, table: pa.Table) -> None:
        import pyarrow.parquet as parquet

        self.create_staging_table(connection, relation, [(name, self.text_type) for name in table.column_names])
        with tempfile.TemporaryDirectory() as scratch:
            path = Path(scratch) / "source.parquet"
            parquet.write_table(table, path)
            self._upload(f"INSERT INTO {relation} SELECT * FROM READ_PARQUET('upload://source')", path)

    def _upload(self, sql: str, path: Path) -> None:
        import requests

        adapter: Any = self._adapter
        with path.open("rb") as handle:
            response = requests.post(
                adapter.url,
                params={"database": adapter.database},
                files={"sql": (None, sql), "source": (path.name, handle)},
                timeout=_UPLOAD_TIMEOUT_S,
            )
        if response.status_code != 200:
            raise RuntimeError(f"Firebolt upload failed with {response.status_code}: {response.text[:1000]} in {sql}")


def _column_type(sql_type: str) -> str:
    return _COLUMN_TYPES.get(sql_type.upper(), sql_type.upper())


def _write_text_parquet(source: Path, target: Path, spec: IngestSpec, width: int) -> None:
    import duckdb

    options = [
        f"delim = {sql_literal(spec.delimiter)}",
        f"quote = {sql_literal(spec.quote or '')}",
        f"header = {str(spec.header).upper()}",
        "auto_detect = FALSE",
        "null_padding = TRUE",
        "strict_mode = FALSE",
        "columns = {" + ", ".join(f"'c{position}': 'VARCHAR'" for position in range(width)) + "}",
    ]
    if spec.null_string is not None:
        options.append(f"nullstr = {sql_literal(spec.null_string)}")
    with duckdb.connect() as local:
        local.execute(
            f"COPY (SELECT * FROM read_csv({sql_literal(str(source))}, {', '.join(options)})) "
            f"TO {sql_literal(str(target))} (FORMAT PARQUET)"
        )
