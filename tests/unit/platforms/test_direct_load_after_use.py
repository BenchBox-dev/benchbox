from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import duckdb
import pytest

from benchbox.core.transaction_primitives.benchmark import TransactionPrimitivesBenchmark
from benchbox.core.tuning.metadata import TuningMetadataManager
from benchbox.platforms.azure_synapse import AzureSynapseAdapter
from benchbox.platforms.base.connection_lifecycle import DATABASE_MARKER
from benchbox.platforms.cedardb import CedarDBAdapter
from benchbox.platforms.fabric_warehouse import FabricWarehouseAdapter
from benchbox.platforms.firebolt import FireboltAdapter
from benchbox.platforms.motherduck import MotherDuckAdapter
from benchbox.platforms.postgresql import PostgreSQLAdapter
from benchbox.platforms.presto import PrestoAdapter
from benchbox.platforms.redshift import RedshiftAdapter
from benchbox.platforms.starburst import StarburstAdapter
from benchbox.platforms.trino import TrinoAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]

DDL = "CREATE TABLE orders (id INTEGER)"


def _benchmark(root: Path) -> Any:
    data = root / "orders.tbl"
    data.write_text("4|\n")
    return SimpleNamespace(
        tables={"orders": data},
        output_dir=root,
        get_schema=lambda: {"orders": {"columns": [{"name": "id", "type": "INTEGER"}]}},
        get_create_tables_sql=lambda *_, **__: DDL,
    )


class _Server:
    def __init__(self, current: str, tables: dict[str, list[str]]) -> None:
        self.current = current
        self.tables = tables
        self.statements: list[str] = []
        self._rows: list[tuple[str, ...]] = []

    def cursor(self) -> _Server:
        return self

    def execute(self, sql: str, params: Any = None) -> None:
        self.statements.append(sql)
        text = " ".join(sql.split())
        lowered = text.lower()
        if lowered in ("select current_database()", "select db_name()"):
            self._rows = [(self.current,)]
        elif lowered.startswith("select count(*)"):
            self._rows = [(0,)]
        elif lowered.startswith("show tables from "):
            self._rows = [(name,) for name in self.tables.get(text.split()[-1].split(".")[-1], [])]
        elif lowered == "show tables" or "current_schema()" in lowered:
            self._rows = [(name,) for name in self.tables.get(self.current, [])]
        elif "table_schema = %s" in lowered or "from pg_namespace" in lowered:
            self._rows = [(name,) for name in self.tables.get(params[0], [])]
        else:
            self._rows = []

    def fetchone(self) -> tuple[str, ...] | None:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[tuple[str, ...]]:
        return self._rows

    def commit(self) -> None:
        pass

    def rollback(self) -> None:
        pass

    def close(self) -> None:
        pass


def _bare(cls: type, **attributes: Any) -> Any:
    adapter = object.__new__(cls)
    adapter.logger = logging.getLogger(__name__)
    for name, value in attributes.items():
        setattr(adapter, name, value)
    return adapter


@pytest.mark.parametrize("current_tables", [[], [DATABASE_MARKER]], ids=["unmarked", "marked_elsewhere"])
@pytest.mark.parametrize("cls", [TrinoAdapter, PrestoAdapter, StarburstAdapter])
def test_trino_family_checks_the_schema_the_rows_go_to(cls: type, current_tables: list[str], tmp_path: Path) -> None:
    adapter = _bare(cls, catalog="hive", schema="s", force_recreate=False, source_catalog=None)
    server = _Server("other", {"other": current_tables, "s": ["orders"]})

    with pytest.raises(RuntimeError, match=r"table\(s\) orders .*add rows"):
        adapter.require_ownership_to_load(_benchmark(tmp_path), server)


def test_redshift_checks_the_configured_schema(tmp_path: Path) -> None:
    adapter = _bare(RedshiftAdapter, database="dev", schema="s", force_recreate=False, table_mode="native")
    server = _Server("other", {"other": [], "s": ["orders"]})

    with pytest.raises(RuntimeError, match=r"table\(s\) orders .*add rows"):
        adapter.require_ownership_to_load(_benchmark(tmp_path), server)


@pytest.mark.parametrize("cls", [FireboltAdapter, FabricWarehouseAdapter])
def test_a_record_does_not_follow_a_database_switch(cls: type, tmp_path: Path) -> None:
    adapter = _bare(cls, database="bench", schema="dbo", force_recreate=False, deployment_mode="cloud")
    adapter._get_existing_tables = lambda connection: connection.tables[connection.current]
    server = _Server("bench", {"bench": [], "theirs": ["orders"]})
    adapter._scope_created_tables(server)
    adapter.remember_created_table(DDL)
    server.current = "theirs"

    with pytest.raises(RuntimeError, match=r"table\(s\) orders .*add rows"):
        adapter.require_ownership_to_load(_benchmark(tmp_path), server)


def test_a_created_table_is_not_loaded_when_the_server_does_not_say_where_it_went(tmp_path: Path) -> None:
    adapter = _bare(FireboltAdapter, database="bench", schema="", force_recreate=False, deployment_mode="cloud")
    adapter._get_existing_tables = lambda connection: ["orders"]
    server = _Server("bench", {})
    server.current = None
    adapter._scope_created_tables(server)
    adapter.remember_created_table(DDL)

    with pytest.raises(RuntimeError, match=r"table\(s\) orders .*add rows"):
        adapter.require_ownership_to_load(_benchmark(tmp_path), server)


@pytest.mark.parametrize("schema", ["public", "bench"])
def test_postgresql_creates_tables_in_the_schema_it_loads(schema: str, tmp_path: Path) -> None:
    adapter = PostgreSQLAdapter(host="localhost", username="u", schema=schema)
    server = _Server("login", {})

    adapter.create_schema(_benchmark(tmp_path), server)

    creates = [index for index, sql in enumerate(server.statements) if "CREATE TABLE" in sql.upper()]
    assert adapter._search_path_sql() in server.statements[: creates[0]]


@pytest.mark.parametrize("failing", ["CREATE TABLE orders (id NOT_A_TYPE)"])
def test_a_failed_create_reports_its_own_error(failing: str, tmp_path: Path) -> None:
    benchmark = _benchmark(tmp_path)
    benchmark.get_create_tables_sql = lambda **_: failing
    adapter = MotherDuckAdapter(token="unused")
    with duckdb.connect() as connection:
        connection.execute("BEGIN")

        with pytest.raises(duckdb.Error, match="NOT_A_TYPE"):
            adapter.create_schema(benchmark, connection)


class _PrestoServer:
    def __init__(self) -> None:
        self.session = "bench.x"
        self.tables = {"bench.x": {"orders"}, "bench.y": {"orders", DATABASE_MARKER}}
        self.changed: list[str] = []
        self._rows: list[tuple[str, ...]] = []

    @property
    def _client_session(self) -> Any:
        catalog, schema = self.session.split(".")
        return SimpleNamespace(catalog=catalog, schema=schema)

    def cursor(self) -> _PrestoServer:
        return self

    def execute(self, sql: str, params: Any = None) -> None:
        words = sql.replace("(", " ( ").split()
        verb = " ".join(words[:2]).upper()
        self._rows = []
        if "current_catalog" in sql:
            raise RuntimeError("Column 'current_catalog' cannot be resolved")
        if verb == "SHOW TABLES":
            namespace = words[3] if len(words) > 3 else self.session
            self._rows = [(name,) for name in sorted(self.tables[namespace])]
        elif verb in ("CREATE TABLE", "DROP TABLE"):
            namespace, name = self._resolve(words[words.index("(") - 1] if verb == "CREATE TABLE" else words[-1])
            if verb == "DROP TABLE":
                self.tables[namespace].discard(name)
            elif name not in self.tables[namespace]:
                self.tables[namespace].add(name)
            elif "IF NOT EXISTS" in sql:
                return
            else:
                raise RuntimeError(f"Table {namespace}.{name} already exists")
            self.changed.append(namespace)
        elif words[0].upper() == "ANALYZE":
            self.changed.append(self._resolve(words[1])[0])

    def _resolve(self, name: str) -> tuple[str, str]:
        namespace, _, table = name.rpartition(".")
        return namespace or self.session, table

    def fetchone(self) -> tuple[str, ...] | None:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[tuple[str, ...]]:
        return self._rows

    def close(self) -> None:
        pass


@pytest.mark.parametrize("cls", [TrinoAdapter, PrestoAdapter, StarburstAdapter])
def test_trino_family_changes_only_the_schema_it_checked(cls: type, tmp_path: Path) -> None:
    adapter = cls(host="localhost", username="u/role", password="pw", catalog="bench", schema="y")
    server = _PrestoServer()

    adapter.create_schema(_benchmark(tmp_path), server)
    adapter.analyze_table(server, "orders")

    assert server.changed
    assert set(server.changed) == {"bench.y"}
    assert server.tables["bench.x"] == {"orders"}


@pytest.mark.parametrize("cls", [TrinoAdapter, PrestoAdapter, StarburstAdapter])
def test_trino_family_marks_only_the_schema_it_checked(cls: type, tmp_path: Path) -> None:
    server = _PrestoServer()
    server.tables["bench.y"] = set()

    def create_schema(schema: str) -> None:
        adapter = cls(host="localhost", username="u/role", password="pw", catalog="bench", schema=schema)
        adapter.create_schema(_benchmark(tmp_path), server)

    create_schema("y")

    assert DATABASE_MARKER in server.tables["bench.y"]
    assert server.tables["bench.x"] == {"orders"}
    with pytest.raises(RuntimeError, match="orders"):
        create_schema("x")
    assert server.tables["bench.x"] == {"orders"}


@pytest.mark.parametrize("cls", [TrinoAdapter, PrestoAdapter])
def test_trino_family_keeps_tuning_metadata_in_the_checked_schema(cls: type) -> None:
    adapter = cls(host="localhost", username="u", catalog="bench", schema="y")
    server = _PrestoServer()

    TuningMetadataManager(adapter, connection=server).create_metadata_table()

    assert "benchbox_tuning_metadata" in server.tables["bench.y"]
    assert server.tables["bench.x"] == {"orders"}


@pytest.mark.parametrize("cls", [FabricWarehouseAdapter, AzureSynapseAdapter])
def test_tsql_creation_target_names_the_database_and_the_schema(cls: type) -> None:
    adapter = _bare(cls, database="bench", schema="sales")

    assert adapter._creation_target(_Server("bench", {})) == ("bench", "sales")


def test_redshift_quotes_the_schema_it_inserts_into(tmp_path: Path) -> None:
    adapter = RedshiftAdapter(host="h.redshift.amazonaws.com", username="u", password="p", schema="my-schema")
    server = _Server("dev", {"my-schema": []})

    adapter._load_table_via_insert(server, "orders", [_benchmark(tmp_path).tables["orders"]], _benchmark(tmp_path))

    assert any(sql.startswith('INSERT INTO "my-schema".orders ') for sql in server.statements)


class _DuckDBCatalog:
    def __init__(self, stored_schema: str) -> None:
        self._connection = duckdb.connect()
        self._connection.execute(f'CREATE SCHEMA "{stored_schema}"')
        self._connection.execute(f'CREATE TABLE "{stored_schema}".orders (id INTEGER)')

    def execute(self, sql: str, params: Any = None) -> None:
        self._connection.execute(sql.replace("%s", "?"), list(params))

    def fetchall(self) -> list[tuple[str, ...]]:
        return self._connection.fetchall()


@pytest.mark.parametrize("stored_schema", ["Bench", "bench"], ids=["case-kept", "case-folded"])
def test_redshift_lists_its_schema_whether_or_not_the_server_keeps_case(stored_schema: str) -> None:
    adapter = RedshiftAdapter(host="h.redshift.amazonaws.com", username="u", password="p", schema="Bench")

    assert adapter._native_tables(_DuckDBCatalog(stored_schema)) == ["orders"]


class _PostgresRelations(_Server):
    def __init__(self, tables: list[str], relations: dict[str, bool]) -> None:
        super().__init__("bench", {"bench": tables})
        self.relations = relations
        self.copied: list[str] = []
        self.listings = 0

    def execute(self, sql: str, params: Any = None) -> None:
        super().execute(sql, params)
        if "information_schema.tables" in sql:
            self.listings += 1
            self._rows = [(name,) for name in self.tables["bench"]]
        elif "c.relkind IN ('r', 'p', 'f', 'v', 'm')" in sql:
            self._rows = list(self.relations.items())

    def copy(self, sql: str) -> Any:
        self.copied.append(sql)
        return MagicMock()


@pytest.mark.parametrize("cls", [PostgreSQLAdapter, CedarDBAdapter])
@pytest.mark.parametrize("is_table", [False, True], ids=["view-or-foreign-table", "unlisted-table"])
@pytest.mark.parametrize("tables", [[], [DATABASE_MARKER]], ids=["looks-empty", "marked"])
def test_postgresql_does_not_load_into_a_relation_missing_from_its_table_list(
    tables: list[str], is_table: bool, cls: type, tmp_path: Path
) -> None:
    adapter = cls(host="localhost", username="u", schema="bench")
    server = _PostgresRelations(tables, {"orders": is_table, "unrelated_view": False})

    with pytest.raises(RuntimeError, match=r"refusing to load table\(s\) orders because .*foreign table"):
        adapter.load_data(_benchmark(tmp_path), server, tmp_path)

    assert server.copied == []


def test_cedardb_does_not_load_through_a_view_that_shares_a_name_with_another_schemas_table(tmp_path: Path) -> None:
    adapter = CedarDBAdapter(host="localhost", username="u", schema="bench")
    server = _PostgresRelations(["orders", DATABASE_MARKER], {"orders": False})

    with pytest.raises(RuntimeError, match=r"refusing to load table\(s\) orders because"):
        adapter.load_data(_benchmark(tmp_path), server, tmp_path)

    assert server.copied == []


@pytest.mark.parametrize("cls", [PostgreSQLAdapter, CedarDBAdapter])
def test_postgresql_loads_the_tables_it_can_list(cls: type, tmp_path: Path) -> None:
    adapter = cls(host="localhost", username="u", schema="bench")
    server = _PostgresRelations(["orders", DATABASE_MARKER], {"orders": True})

    adapter.load_data(_benchmark(tmp_path), server, tmp_path)

    assert len(server.copied) == 1
    assert server.listings == 1


def test_cedardb_loads_a_table_it_created_but_does_not_list(tmp_path: Path) -> None:
    adapter = CedarDBAdapter(host="localhost", username="u", schema="bench")
    server = _PostgresRelations([], {"orders": True})
    adapter._scope_created_tables(server)
    adapter.remember_created_table(DDL)

    adapter.load_data(_benchmark(tmp_path), server, tmp_path)

    assert len(server.copied) == 1


def test_creating_more_tables_does_not_ask_more_often_where_they_go(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    benchmark = _benchmark(tmp_path)

    def times_asked(tables: int) -> int:
        adapter = MotherDuckAdapter(token="unused")
        asked: list[Any] = []
        target = adapter._creation_target
        monkeypatch.setattr(
            adapter, "_creation_target", lambda connection: asked.append(connection) or target(connection)
        )
        benchmark.get_create_tables_sql = lambda **_: ";".join(f"CREATE TABLE t{n} (id INTEGER)" for n in range(tables))
        with duckdb.connect() as connection:
            adapter.create_schema(benchmark, connection)
        return len(asked)

    assert times_asked(tables=5) == times_asked(tables=1)


def test_a_second_schema_creation_records_the_schema_the_connection_moved_to(tmp_path: Path) -> None:
    adapter = MotherDuckAdapter(token="unused")
    benchmark = _benchmark(tmp_path)
    with duckdb.connect() as connection:
        connection.execute("CREATE SCHEMA second")
        adapter.create_schema(benchmark, connection)
        connection.execute("USE second")
        benchmark.get_create_tables_sql = lambda **_: "CREATE TABLE lineitem (id INTEGER)"

        adapter.create_schema(benchmark, connection)

    assert adapter._creation_namespace[-1] == "second"
    assert adapter._session_created_tables == {"lineitem"}


def test_postgresql_keeps_the_server_search_path_behind_public() -> None:
    adapter = PostgreSQLAdapter(host="localhost", username="u", schema="public")
    server = _Server("login", {})

    adapter._use_load_schema(server)

    assert "current_setting('search_path')" in server.statements[-1]
    assert "'public'" in server.statements[-1]


@pytest.mark.parametrize("schema", ["x", "y"])
def test_presto_claims_a_staging_table_only_from_the_session_it_was_created_in(
    schema: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = PrestoAdapter(host="localhost", username="u", catalog="bench", schema="y")
    server = _PrestoServer()
    server.session = f"bench.{schema}"
    recorded: list[str] = []
    benchmark = object.__new__(TransactionPrimitivesBenchmark)
    monkeypatch.setattr(benchmark, "record_created_staging_table", lambda _, name: recorded.append(name), raising=False)

    adapter._record_primitive_table_created(benchmark, server, "orders")

    assert recorded == (["orders"] if schema == "y" else [])
