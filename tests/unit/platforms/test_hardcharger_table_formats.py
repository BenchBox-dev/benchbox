from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import pytest

from benchbox.platforms.hardcharger import HardchargerAdapter, HardchargerExtensionUnavailable

pytestmark = [pytest.mark.unit, pytest.mark.medium]


class Server:
    def __init__(self, relations: dict[str, str] | None = None, rows: int = 7, failing: tuple[str, ...] = ()) -> None:
        self.relations = relations or {}
        self.rows = rows
        self.failing = failing
        self.sent: list[str] = []

    def rows_for(self, connection: Any, sql: str, parameters: Any = None) -> list[Any]:
        self.sent.append(sql)
        if any(sql.startswith(prefix) for prefix in self.failing):
            raise RuntimeError(f"server refused: {sql}")
        if "table_type FROM information_schema.tables" in sql:
            kind = self.relations.get(parameters[0])
            return [] if kind is None else [(kind,)]
        if sql.startswith("SELECT count(*)"):
            return [(self.rows,)]
        return []


def adapter_with(server: Server, **options: Any) -> HardchargerAdapter:
    adapter = HardchargerAdapter(dry_run=True, schema="bench", **options)
    patcher = patch.object(target=adapter, attribute="_rows", side_effect=server.rows_for)
    patcher.start()
    return adapter


@pytest.fixture(autouse=True)
def _stop_patches() -> Any:
    yield
    patch.stopall()


def stub_benchmark(tables: dict[str, Path]) -> Mock:
    benchmark = Mock()
    benchmark.tables = tables
    benchmark.get_table_loading_order.side_effect = lambda names: sorted(names)
    benchmark.get_schema.return_value = {}
    return benchmark


def views(server: Server) -> list[str]:
    return [sql for sql in server.sent if sql.startswith("CREATE OR REPLACE VIEW")]


def test_parquet_sources_become_views_over_read_parquet(tmp_path: Path) -> None:
    part = tmp_path / "nation.parquet"
    part.touch()
    server = Server(rows=25)
    adapter = adapter_with(server)
    counts, _, _ = adapter.create_external_tables(stub_benchmark({"nation": part}), Mock(), tmp_path)
    assert counts == {"nation": 25}
    assert views(server) == [f"CREATE OR REPLACE VIEW \"nation\" AS SELECT * FROM read_parquet('{part}')"]
    assert not any(sql.startswith(("LOAD", "INSTALL")) for sql in server.sent)
    assert adapter.external_format == "parquet"


def test_delimited_sources_use_read_csv_with_the_benchmark_columns(tmp_path: Path) -> None:
    tbl = tmp_path / "region.tbl"
    tbl.write_text("0|AFRICA|\n")
    benchmark = stub_benchmark({"region": tbl})
    benchmark.get_schema.return_value = {"region": {"columns": [{"name": "r_regionkey"}, {"name": "r_name"}]}}
    server = Server()
    adapter = adapter_with(server)
    adapter.create_external_tables(benchmark, Mock(), tmp_path)
    (view,) = views(server)
    assert "read_csv(" in view
    assert "'r_regionkey'" in view
    assert adapter.external_format == "tbl"


@pytest.mark.parametrize(
    argnames=("marker", "extension", "scan"),
    argvalues=[("_delta_log", "delta", "delta_scan"), ("metadata", "iceberg", "iceberg_scan")],
)
def test_table_format_sources_load_their_extension_once(tmp_path: Path, marker: str, extension: str, scan: str) -> None:
    tables = {}
    for name in ("lineitem", "orders"):
        root = tmp_path / name
        (root / marker).mkdir(parents=True)
        tables[name] = root
    server = Server()
    adapter = adapter_with(server)
    adapter.create_external_tables(stub_benchmark(tables), Mock(), tmp_path)
    assert server.sent.count(f"LOAD {extension}") == 1
    assert [sql.split(" FROM ")[1].split("(")[0] for sql in views(server)] == [scan, scan]
    assert adapter.external_format == extension


def test_extension_is_installed_when_load_fails(tmp_path: Path) -> None:
    root = tmp_path / "nation"
    (root / "_delta_log").mkdir(parents=True)

    class Installing(Server):
        def rows_for(self, connection: Any, sql: str, parameters: Any = None) -> list[Any]:
            if sql == "LOAD delta" and "INSTALL delta" not in self.sent:
                self.sent.append(sql)
                raise RuntimeError("not installed")
            return super().rows_for(connection, sql, parameters)

    server = Installing()
    adapter_with(server).create_external_tables(stub_benchmark({"nation": root}), Mock(), tmp_path)
    assert server.sent[:3] == ["LOAD delta", "INSTALL delta", "LOAD delta"]


def test_missing_server_extension_is_an_explicit_error(tmp_path: Path) -> None:
    root = tmp_path / "nation"
    (root / "metadata").mkdir(parents=True)
    server = Server(failing=("LOAD iceberg", "INSTALL iceberg"))
    with pytest.raises(expected_exception=HardchargerExtensionUnavailable, match="iceberg extension"):
        adapter_with(server).create_external_tables(stub_benchmark({"nation": root}), Mock(), tmp_path)
    assert views(server) == []


def test_existing_views_are_replaced_but_tables_are_never_dropped(tmp_path: Path) -> None:
    part = tmp_path / "nation.parquet"
    part.touch()
    server = Server(relations={"nation": "VIEW"})
    adapter_with(server).create_external_tables(stub_benchmark({"nation": part}), Mock(), tmp_path)
    assert len(views(server)) == 1
    assert not any(sql.startswith("DROP") for sql in server.sent)

    server = Server(relations={"nation": "BASE TABLE"})
    with pytest.raises(expected_exception=RuntimeError, match=r"bench already has a table named nation.*--force"):
        adapter_with(server).create_external_tables(stub_benchmark({"nation": part}), Mock(), tmp_path)
    assert views(server) == []
    assert not any(sql.startswith("DROP") for sql in server.sent)


def test_unreadable_sources_are_rejected_before_any_statement(tmp_path: Path) -> None:
    server = Server()
    with pytest.raises(expected_exception=FileNotFoundError, match="missing"):
        adapter_with(server).create_external_tables(
            stub_benchmark({"nation": tmp_path / "missing.parquet"}), Mock(), tmp_path
        )
    assert server.sent == []


def test_rebuild_drops_views_with_drop_view() -> None:
    server = Server(relations={"a": "VIEW", "b": "BASE TABLE"})
    adapter = adapter_with(server, force_recreate=True)
    with (
        patch.object(target=adapter, attribute="_get_expected_tables", return_value=["A", "B"]),
        patch.object(target=adapter, attribute="_connect"),
    ):
        adapter._drop_benchmark_tables()
    assert [sql for sql in server.sent if sql.startswith("DROP")] == [
        'DROP TABLE IF EXISTS "b"',
        'DROP VIEW IF EXISTS "a"',
    ]


def test_views_that_no_longer_resolve_do_not_count_as_loaded() -> None:
    class Stale(Server):
        def rows_for(self, connection: Any, sql: str, parameters: Any = None) -> list[Any]:
            if sql.startswith("SELECT lower(table_name)"):
                return [("a", "VIEW"), ("b", "BASE TABLE")]
            if sql == 'SELECT count(*) FROM "a"':
                raise RuntimeError("Catalog Error: catalog does not exist")
            return super().rows_for(connection, sql, parameters)

    adapter = adapter_with(Stale(rows=3))
    assert adapter._loaded_rows(connection=Mock(), tables=["a", "b"]) == {"b": 3}
