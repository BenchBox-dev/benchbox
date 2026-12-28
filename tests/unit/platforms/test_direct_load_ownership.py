from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from benchbox.platforms.base.connection_lifecycle import DATABASE_MARKER
from benchbox.platforms.base.data_loading import DataSource
from benchbox.platforms.bigquery import BigQueryAdapter
from benchbox.platforms.databend.adapter import DatabendAdapter
from benchbox.platforms.snowflake import SnowflakeAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]


class _Server:
    def __init__(self, tables: dict[str, list[str]]) -> None:
        self.tables = tables
        self.changes: list[str] = []
        self._result: list[tuple[int]] = []
        self.sfqid = None

    def cursor(self) -> _Server:
        return self

    def close(self) -> None:
        pass

    def execute(self, sql: str, params: Any = None) -> None:
        words = sql.split()
        if words[0] in {"CREATE", "DROP", "TRUNCATE", "COPY", "PUT", "INSERT", "DELETE"}:
            self.changes.append(sql)
        if sql.startswith("SELECT COUNT(*) FROM"):
            self._result = [(len(self.tables[self._name(words[3])]),)]
        elif sql.startswith("TRUNCATE TABLE"):
            self.tables[self._name(words[2])].clear()
        elif words[:2] == ["COPY", "INTO"]:
            self.tables[self._name(words[2])].append("loaded")
        else:
            self._result = []

    def exec(self, sql: str) -> None:
        self.execute(sql)

    def query_iter(self, sql: str) -> list[tuple[int]]:
        self.execute(sql)
        return self._result

    def fetchone(self) -> tuple[int] | None:
        return self._result[0] if self._result else None

    def fetchall(self) -> list[tuple[int]]:
        return self._result

    @staticmethod
    def _name(identifier: str) -> str:
        return identifier.strip('"`').lower()


def _bigquery(monkeypatch: pytest.MonkeyPatch, server: _Server) -> Any:
    adapter = BigQueryAdapter(project_id="p", dataset_id="d")

    def overwrite(connection: Any, table_name: str, *_: Any, **__: Any) -> int:
        server.tables[table_name.lower()][:] = ["loaded"]
        return 1

    monkeypatch.setattr(adapter, "_load_table_direct", overwrite)
    monkeypatch.setattr(adapter, "_get_table_row_count", lambda _, name: len(server.tables[name.lower()]))
    return adapter


def _snowflake(monkeypatch: pytest.MonkeyPatch, server: _Server) -> Any:
    return SnowflakeAdapter(account="a", username="u", password="p", compute_resource="w")


def _databend(monkeypatch: pytest.MonkeyPatch, server: _Server) -> Any:
    adapter = DatabendAdapter(host="localhost", username="u", password="p")

    def append(connection: Any, table_name_quoted: str, *_: Any, **__: Any) -> int:
        server.tables["orders"].append("loaded")
        return 1

    monkeypatch.setattr(adapter, "_insert_files_batched", append)
    return adapter


@pytest.fixture(params=[_bigquery, _snowflake, _databend], ids=["bigquery", "snowflake", "databend"])
def load(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    data_file = tmp_path / "orders.tbl"
    data_file.write_text("1|\n")

    def run(server: _Server) -> None:
        for module in ("bigquery", "snowflake", "databend.adapter"):
            monkeypatch.setattr(
                f"benchbox.platforms.{module}.check_platform_dependencies", lambda *a, **k: (True, []), raising=False
            )
        adapter = request.param(monkeypatch, server)
        monkeypatch.setattr(adapter, "_get_existing_tables", lambda _: list(server.tables))
        data = DataSource(source_type="test", tables={"orders": [data_file]})
        monkeypatch.setattr(adapter, "_resolve_data_files", lambda *_: data)
        adapter.load_data(SimpleNamespace(), server, tmp_path)

    return run


def test_a_users_rows_survive_a_direct_load(load: Any) -> None:
    server = _Server({"orders": ["a user's row"]})

    with pytest.raises(RuntimeError, match="refusing to replace.*orders"):
        load(server)

    assert server.tables["orders"] == ["a user's row"]
    assert server.changes == []


def test_benchbox_tables_load_a_second_time(load: Any) -> None:
    server = _Server({"orders": [], DATABASE_MARKER: []})

    load(server)
    load(server)

    assert "loaded" in server.tables["orders"]


def test_empty_tables_in_an_unmarkable_database_are_loaded(load: Any) -> None:
    server = _Server({"orders": [], "someone_elses": ["row"]})

    load(server)

    assert server.tables["orders"] == ["loaded"]
    assert server.tables["someone_elses"] == ["row"]
