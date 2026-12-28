from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from benchbox.clickbench import ClickBench
from benchbox.core.runner.runner import _file_layout_identity
from benchbox.platforms.sqlite import SQLiteAdapter
from tests.unit.platforms.test_server_database_marker import _ServerAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]

SORTED = {"tables": {"hits": {"sort": [{"name": "eventdate"}]}}}
CHANGES = {
    "part_count": ({"data_organization": {"parts": 2}}, None, None),
    "manifest_sort": ({}, None, SORTED),
    "partition": ({"data_organization": {"partition": ["eventdate"]}}, None, None),
    "table_format": ({}, "parquet", None),
    "codec": ({"table_format_compression": "gzip"}, "parquet", None),
}


class _Target:
    def __init__(self, kind: str, root: Path):
        self.kind = kind
        self.storage = root / "database"
        self.data = root / "data"
        self.data.mkdir()

    def run(
        self,
        rows: str,
        options: dict[str, Any] | None = None,
        table_format: str | None = None,
        organization: dict[str, Any] | None = None,
        **config: Any,
    ) -> bool:
        manifest = {"version": 2, "tables": {}, **({"data_organization": organization} if organization else {})}
        (self.data / "_datagen_manifest.json").write_text(json.dumps(manifest))
        benchmark = ClickBench(scale_factor=0.01, output_dir=self.data)
        if self.kind == "file":
            adapter: Any = SQLiteAdapter(database_path=str(self.storage), **config)
        else:
            adapter = _ServerAdapter(self.storage, **config)
        adapter.benchmark = adapter.benchmark_instance = benchmark

        def create_schema(benchmark: Any, connection: Any) -> float:
            connection.execute("CREATE TABLE hits (v TEXT)")
            return 0.0

        def load_data(benchmark: Any, connection: Any, data_dir: Any) -> tuple:
            connection.execute("INSERT INTO hits VALUES (?)", (rows,))
            return {"hits": 1}, 0.0, None

        adapter.create_schema = create_schema
        adapter.load_data = load_data
        adapter.load_file_layout = _file_layout_identity(benchmark, options or {}, table_format)
        connection = adapter.create_connection()
        try:
            if adapter.database_was_reused:
                adapter._setup_reused_database_phases(benchmark, connection)
            else:
                adapter._setup_fresh_database_phases(benchmark, connection, None)
            connection.commit()
            return adapter.database_was_reused
        finally:
            connection.close()

    def loaded(self) -> list[tuple]:
        with closing(sqlite3.connect(self.storage)) as connection:
            return connection.execute("SELECT v FROM hits").fetchall()


@pytest.mark.parametrize("change", CHANGES)
@pytest.mark.parametrize("kind", ["file", "server"])
def test_changed_file_layout_needs_an_explicit_reload(tmp_path: Path, kind: str, change: str) -> None:
    options, table_format, organization = CHANGES[change]
    baseline_format = "parquet" if change == "codec" else None
    target = _Target(kind, tmp_path)
    assert target.run("old", table_format=baseline_format) is False
    assert target.run("old", table_format=baseline_format) is True

    for _ in range(2):
        with pytest.raises(RuntimeError, match="left unchanged.*--platform-option force_recreate=true"):
            target.run("new", options, table_format, organization)
        assert target.loaded() == [("old",)]

    assert target.run("new", options, table_format, organization, force_recreate=True) is False
    assert target.loaded() == [("new",)]
    assert target.run("new", options, table_format, organization) is True
    with pytest.raises(RuntimeError, match="force_recreate=true"):
        target.run("old", table_format=baseline_format)
    assert target.loaded() == [("new",)]
