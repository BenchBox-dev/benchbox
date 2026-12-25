from __future__ import annotations

import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from packaging.version import Version

from benchbox.core.tpcdi.platform_profile import profile_for
from benchbox.platforms.clickhouse_local_tpcdi import (
    SESSION_SETTINGS,
    ClickHouseLocalTPCDIHooks,
    _client,
    _column_type,
    _literal,
)
from benchbox.platforms.starrocks.stream_load import file_chunks

if TYPE_CHECKING:
    import pyarrow as pa

    from benchbox.core.tpcdi.etl.ingest_spec import IngestSpec

PLATFORM = "clickhouse-server"


class _ServerSideParameters:
    def __init__(self, client: Any):
        self.client = client

    def execute(self, sql: str, parameters: Mapping[str, Any] | None = None) -> Any:
        if not parameters:
            return self.client.execute(sql)
        return self.client.execute(sql, dict(parameters), settings={"server_side_params": True})


class ClickHouseServerTPCDIHooks(ClickHouseLocalTPCDIHooks):
    platform = PLATFORM

    def prepare_session(self, connection: Any) -> None:
        from benchbox.core.run_service import RunRefusedError

        profile = profile_for(PLATFORM)
        assert profile is not None
        tested = profile.qualified_version
        found = str(connection.execute("SELECT version()").fetchone()[0])
        if Version(found) < Version(tested):
            raise RunRefusedError(
                f"TPC-DI on ClickHouse server needs version {tested} or newer (tested: {tested}); found {found}. "
                f"Start a clickhouse/clickhouse-server:{tested} server, for example with "
                "docker/clickhouse/docker-compose.tpcdi.yml over docker/clickhouse/docker-compose.yml, or use --platform clickhouse-local."
            )
        super().prepare_session(connection)

    @staticmethod
    def _run(client: Any, sql: str, bound: dict[str, Any] | None) -> Any:
        return ClickHouseLocalTPCDIHooks._run(_ServerSideParameters(client), sql, bound)

    def load_files(self, connection: Any, relation: str, spec: IngestSpec, paths: Sequence[str]) -> None:
        client = _client(connection)
        if not paths:
            raise FileNotFoundError(f"No input matches {spec.parameter}")
        columns = [(name.lower(), _column_type(sql_type)) for name, sql_type in spec.columns]
        definition = [f"{name} {column_type}" for name, column_type in columns]
        if spec.filename:
            definition.append("filename String")
        client.execute(f"CREATE TABLE {relation} ({', '.join(definition)}) ENGINE = MergeTree ORDER BY tuple()")
        structure = _literal(", ".join(f"{name} {column_type}" for name, column_type in columns))
        settings: dict[str, object] = {
            **SESSION_SETTINGS,
            "format_csv_delimiter": spec.delimiter,
            "format_csv_allow_double_quotes": int(spec.quote == '"'),
            "format_csv_allow_single_quotes": int(spec.quote == "'"),
            "input_format_csv_allow_variable_number_of_columns": 1,
            "input_format_csv_trim_whitespaces": 0,
            "input_format_csv_skip_first_lines": int(spec.header),
        }
        if spec.null_string is not None:
            settings["format_csv_null_representation"] = spec.null_string
        names = ", ".join(name for name, _ in columns)
        for path in paths:
            tagged = f", {_literal(path)} AS filename" if spec.filename else ""
            client.insert_stream(
                relation,
                "CSV",
                file_chunks(Path(path)),
                settings,
                source=f"SELECT {names}{tagged} FROM input({structure}) ",
            )

    def load_arrow(self, connection: Any, relation: str, table: pa.Table) -> None:
        client = _client(connection)
        import pyarrow.parquet as parquet

        definition = ", ".join(f"{name} Nullable(String)" for name in table.column_names)
        client.execute(f"CREATE TABLE {relation} ({definition}) ENGINE = MergeTree ORDER BY tuple()")
        with tempfile.TemporaryDirectory() as scratch:
            path = Path(scratch) / "source.parquet"
            parquet.write_table(table, path)
            with path.open("rb") as handle:
                client.insert_stream(relation, "Parquet", handle, SESSION_SETTINGS)
