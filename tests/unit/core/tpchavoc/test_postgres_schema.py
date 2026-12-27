from __future__ import annotations

import re
from types import SimpleNamespace
from typing import Any

import pytest

from benchbox.core.tpchavoc import equivalence
from benchbox.platforms import postgresql

pytestmark = [pytest.mark.unit, pytest.mark.medium]

_TABLES = ("lineitem", "orders", "partsupp", "part", "customer", "supplier", "nation", "region")


class _Server:
    def __init__(self) -> None:
        self.schemas: dict[str, dict[str, str]] = {"public": {"orders": "a user's orders"}}
        self.broken = False


class _Connection:
    def __init__(self, server: _Server) -> None:
        self.server = server
        self.search_path = ["public"]
        self.autocommit = False

    def cursor(self) -> _Connection:
        return self

    def execute(self, sql: str, params: Any = None) -> None:
        text = " ".join(sql.split())
        if match := re.match(r'SET search_path TO "(\w+)", public', text):
            self.search_path = [match[1], "public"]
        elif match := re.match(r'CREATE SCHEMA (?:IF NOT EXISTS )?"(\w+)"', text):
            self.server.schemas.setdefault(match[1], {})
        elif match := re.match(r'DROP SCHEMA (IF EXISTS )?"(\w+)" CASCADE', text):
            if match[1]:
                self.server.schemas.pop(match[2], None)
            else:
                del self.server.schemas[match[2]]
        elif match := re.match(r'CREATE TABLE "?(\w+)"?', text):
            tables = self.server.schemas[self.search_path[0]]
            if match[1] in tables:
                raise RuntimeError(f"relation {match[1]} already exists")
            tables[match[1]] = "benchbox"
        elif match := re.match(r'DROP TABLE IF EXISTS "(\w+)"', text):
            for schema in self.search_path:
                if self.server.schemas[schema].pop(match[1], None):
                    break

    def fetchone(self) -> tuple[int]:
        return (1,)

    def fetchall(self) -> list[tuple[Any, ...]]:
        return []

    def commit(self) -> None:
        pass

    def rollback(self) -> None:
        if self.server.broken:
            raise ConnectionError("the connection is closed")

    def close(self) -> None:
        pass


def test_the_postgres_check_run_twice_leaves_a_users_orders_table(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    server = _Server()
    ddl = "; ".join(f"CREATE TABLE {table} (k INTEGER)" for table in _TABLES)
    adapter = postgresql.PostgreSQLAdapter
    monkeypatch.setattr(equivalence, "_generate_tpch", lambda *_: (tmp_path, SimpleNamespace(), SimpleNamespace()))
    monkeypatch.setattr(postgresql.psycopg, "connect", lambda **_: _Connection(server))
    monkeypatch.setattr(adapter, "check_server_database_exists", lambda self, **_: True)
    monkeypatch.setattr(adapter, "_create_schema_with_tuning", lambda *_, **__: ddl)
    monkeypatch.setattr(adapter, "load_data", lambda *_: (dict.fromkeys(_TABLES, 1), 0.0, None))

    for _ in range(2):
        with equivalence.postgres_with_tpch(0.01, tmp_path):
            assert len(server.schemas) == 2

    assert server.schemas == {"public": {"orders": "a user's orders"}}


@pytest.mark.parametrize("lost", ["connection", "schema"])
def test_a_failed_load_reports_its_own_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Any, lost: str) -> None:
    server = _Server()
    adapter = postgresql.PostgreSQLAdapter

    def fail(*_: Any) -> None:
        if lost == "connection":
            server.broken = True
        else:
            for schema in [name for name in server.schemas if name != "public"]:
                del server.schemas[schema]
        raise RuntimeError("load failed")

    monkeypatch.setattr(equivalence, "_generate_tpch", lambda *_: (tmp_path, SimpleNamespace(), SimpleNamespace()))
    monkeypatch.setattr(postgresql.psycopg, "connect", lambda **_: _Connection(server))
    monkeypatch.setattr(adapter, "check_server_database_exists", lambda self, **_: True)
    monkeypatch.setattr(adapter, "_create_schema_with_tuning", lambda *_, **__: "CREATE TABLE orders (k INTEGER)")
    monkeypatch.setattr(adapter, "load_data", fail)

    with pytest.raises(RuntimeError, match="load failed"), equivalence.postgres_with_tpch(0.01, tmp_path):
        pass
