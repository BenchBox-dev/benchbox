from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import pytest

from benchbox.core.exceptions import ConfigurationError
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
        if sql.startswith("SELECT lower(table_name) FROM"):
            return [(name,) for name in self.relations]
        if sql.startswith("SELECT lower(table_name)"):
            return list(self.relations.items())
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
    part.write_bytes(b"data")
    server = Server(rows=25)
    adapter = adapter_with(server)
    counts, _, _ = adapter.create_external_tables(stub_benchmark({"nation": part}), Mock(), tmp_path)
    assert counts == {"nation": 25}
    source = f"read_parquet('{part}', hive_partitioning=false)"
    assert views(server) == [f'CREATE OR REPLACE VIEW "nation" AS SELECT * FROM {source}']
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
    extension_statements = [sql for sql in server.sent if sql.startswith(("LOAD", "INSTALL"))]
    assert extension_statements == ["LOAD delta", "INSTALL delta", "LOAD delta"]


def test_missing_server_extension_is_an_explicit_error(tmp_path: Path) -> None:
    root = tmp_path / "nation"
    (root / "metadata").mkdir(parents=True)
    server = Server(failing=("LOAD iceberg", "INSTALL iceberg"))
    with pytest.raises(expected_exception=HardchargerExtensionUnavailable, match="iceberg extension"):
        adapter_with(server).create_external_tables(stub_benchmark({"nation": root}), Mock(), tmp_path)
    assert views(server) == []


def test_existing_views_are_replaced_but_tables_are_never_dropped(tmp_path: Path) -> None:
    part = tmp_path / "nation.parquet"
    part.write_bytes(b"data")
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
    with pytest.raises(expected_exception=ConfigurationError, match="missing"):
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


@pytest.mark.parametrize(
    ("mode", "kind", "reusable"),
    [
        ("native", "VIEW", False),
        ("external", "BASE TABLE", False),
        ("native", "BASE TABLE", True),
        ("external", "VIEW", False),
    ],
)
def test_only_native_tables_can_be_reused_with_matching_counts(mode: str, kind: str, reusable: bool) -> None:
    adapter = adapter_with(Server(relations={"nation": kind}, rows=25), allow_unverified_reuse=True)
    adapter.table_mode = mode
    with (
        patch.object(target=adapter, attribute="_get_expected_tables", return_value=["NATION"]),
        patch.object(target=adapter, attribute="_connect"),
        patch.object(target=adapter, attribute="_generated_rows", return_value={"nation": 25}),
    ):
        assert adapter.check_benchmark_tables_exist() is reusable


def test_views_that_no_longer_resolve_do_not_count_as_loaded() -> None:
    server = Server(relations={"a": "VIEW", "b": "BASE TABLE"}, rows=3, failing=('SELECT count(*) FROM "a"',))
    adapter = adapter_with(server)
    assert adapter._loaded_rows(connection=Mock(), tables=["a", "b"]) == {"b": 3}


def lake(tmp_path: Path, table: str) -> Path:
    root = tmp_path / f"{table}_ducklake"
    (root / "data").mkdir(parents=True)
    (root / "metadata.ducklake").touch()
    return root


def test_ducklake_sources_are_attached_read_only_and_viewed(tmp_path: Path) -> None:
    tables = {name: lake(tmp_path, name) for name in ("nation", "region")}
    server = Server(rows=5)
    adapter = adapter_with(server)
    counts, _, _ = adapter.create_external_tables(stub_benchmark(tables), Mock(), tmp_path)
    assert counts == {"nation": 5, "region": 5}
    attaches = [sql for sql in server.sent if sql.startswith("ATTACH")]
    assert len(attaches) == 2
    for name, attach in zip(("nation", "region"), attaches, strict=True):
        root = tables[name]
        assert attach.startswith(f"ATTACH IF NOT EXISTS 'ducklake:{root / 'metadata.ducklake'}' AS benchbox_lake_")
        assert attach.endswith(f"(DATA_PATH '{root / 'data'}', READ_ONLY)")
    assert server.sent.count("LOAD ducklake") == 2
    aliases = [attach.split(" AS ")[1].split(" ")[0] for attach in attaches]
    assert views(server) == [
        f'CREATE OR REPLACE VIEW "nation" AS SELECT * FROM {aliases[0]}.main."nation"',
        f'CREATE OR REPLACE VIEW "region" AS SELECT * FROM {aliases[1]}.main."region"',
    ]
    assert adapter.external_format == "ducklake"


def test_every_new_session_reattaches_the_lakes_the_views_need(tmp_path: Path) -> None:
    server = Server()
    adapter = adapter_with(server)
    adapter._driver = Mock()
    adapter.create_external_tables(stub_benchmark({"nation": lake(tmp_path, "nation")}), Mock(), tmp_path)
    (attach,) = [sql for sql in server.sent if sql.startswith("ATTACH")]
    server.sent.clear()
    adapter.new_stream_connection(connection=None)
    assert server.sent == [attach]


def test_native_ducklake_load_copies_on_the_server_then_detaches_without_leaking_into_new_sessions(
    tmp_path: Path,
) -> None:
    from benchbox.platforms.hardcharger import HardchargerIngestHandler

    class Counting(Server):
        def rows_for(self, connection: Any, sql: str, parameters: Any = None) -> list[Any]:
            if sql.startswith("SELECT count(*)"):
                self.sent.append(sql)
                return [(4 if "INSERT INTO" in " ".join(self.sent) else 0,)]
            return super().rows_for(connection, sql, parameters)

    server = Counting()
    adapter = adapter_with(server)
    handler = HardchargerIngestHandler(data_source=Mock(), adapter=adapter)
    root = lake(tmp_path, "nation")
    assert handler.load_table("NATION", root, Mock(), Mock(), Mock()) == 4
    alias = next(sql for sql in server.sent if sql.startswith("ATTACH")).split(" AS ")[1].split(" ")[0]
    assert f'INSERT INTO "nation" SELECT * FROM {alias}.main."nation"' in server.sent
    assert f"DETACH IF EXISTS {alias}" in server.sent
    server.sent.clear()
    adapter._driver = Mock()
    adapter.new_stream_connection(connection=None)
    assert not any(sql.startswith("ATTACH") for sql in server.sent)


class IngestCursor:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, list[int]]] = []
        self.tables: list[Any] = []

    def execute(self, sql: str) -> None:
        assert sql.endswith("LIMIT 0")

    def fetch_arrow_table(self) -> Any:
        return nation().schema.empty_table()

    def adbc_ingest(self, table_name: str, data: Any, mode: str) -> int:
        batches = list(data)
        self.calls.append((table_name, mode, [batch.num_rows for batch in batches]))
        self.tables.extend(batches)
        return sum(batch.num_rows for batch in batches)

    def close(self) -> None:
        pass


def ingest_through(path: Path) -> tuple[int, IngestCursor]:
    from benchbox.platforms.hardcharger import HardchargerIngestHandler

    cursor = IngestCursor()
    connection = Mock()
    connection.cursor.return_value = cursor
    handler = HardchargerIngestHandler(data_source=Mock(), adapter=adapter_with(Server()))
    return handler.load_table("NATION", path, connection, Mock(), Mock()), cursor


def nation() -> Any:
    import pyarrow as pa

    return pa.table({"n_nationkey": pa.array([0, 1, 2], pa.int32()), "n_name": ["ALGERIA", "ARGENTINA", "BRAZIL"]})


def test_native_delta_streams_arrow_batches_into_the_table(tmp_path: Path) -> None:
    deltalake = pytest.importorskip("deltalake")
    root = tmp_path / "nation_delta"
    deltalake.write_deltalake(str(root), nation())
    rows, cursor = ingest_through(root)
    assert rows == 3
    assert [(name, mode) for name, mode, _ in cursor.calls] == [("nation", "append")]
    assert sum(batch.num_rows for batch in cursor.tables) == 3
    assert cursor.tables[0].column("n_name").to_pylist() == ["ALGERIA", "ARGENTINA", "BRAZIL"]


def test_native_iceberg_streams_arrow_batches_into_the_table(tmp_path: Path) -> None:
    pytest.importorskip("pyiceberg")
    pytest.importorskip("sqlalchemy")
    from pyiceberg.catalog.sql import SqlCatalog

    catalog = SqlCatalog("test", uri=f"sqlite:///{tmp_path / 'catalog.db'}", warehouse=str(tmp_path / "warehouse"))
    catalog.create_namespace("ns")
    table = catalog.create_table("ns.nation", schema=nation().schema)
    table.append(nation())
    root = Path(table.location().removeprefix("file://"))
    catalog.engine.dispose()
    rows, cursor = ingest_through(root)
    assert rows == 3
    assert [(name, mode) for name, mode, _ in cursor.calls] == [("nation", "append")]
    assert cursor.tables[0].column("n_nationkey").to_pylist() == [0, 1, 2]


@pytest.mark.parametrize(
    argnames=("marker", "module"), argvalues=[("_delta_log", "deltalake"), ("metadata", "pyiceberg.table")]
)
def test_missing_table_format_reader_names_the_extra_to_install(
    tmp_path: Path, marker: str, module: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    root = tmp_path / "nation"
    (root / marker).mkdir(parents=True)
    (root / "metadata").mkdir(exist_ok=True)
    (root / "metadata" / "v1.metadata.json").write_text("{}")
    monkeypatch.setitem(sys.modules, module, None)
    with pytest.raises(expected_exception=RuntimeError, match=r"requires the '\w+' package.*table-formats"):
        ingest_through(root)


def test_iceberg_scan_targets_the_latest_metadata_file_when_there_is_no_version_hint(tmp_path: Path) -> None:
    root = tmp_path / "nation"
    (root / "metadata").mkdir(parents=True)
    for version in (1, 2):
        (root / "metadata" / f"0000{version}-abc.metadata.json").write_text("{}")
    server = Server()
    adapter_with(server).create_external_tables(stub_benchmark({"nation": root}), Mock(), tmp_path)
    (view,) = views(server)
    assert view.endswith(f"iceberg_scan('{root / 'metadata' / '00002-abc.metadata.json'}')")
