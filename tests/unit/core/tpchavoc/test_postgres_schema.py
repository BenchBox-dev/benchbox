from __future__ import annotations

import re
from types import SimpleNamespace
from typing import Any

import psycopg
import pytest

from benchbox.core.tpchavoc import equivalence
from benchbox.platforms import postgresql

pytestmark = [pytest.mark.unit, pytest.mark.medium]

_TABLES = ("lineitem", "orders", "partsupp", "part", "customer", "supplier", "nation", "region")


class _Server:
    def __init__(self) -> None:
        self.schemas: dict[str, dict[str, str]] = {"public": {"orders": "a user's orders"}}
        self.broken = False
        self.drop_error: Exception | None = None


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
            if self.server.drop_error:
                raise self.server.drop_error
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


def _connect(server: _Server) -> Any:
    def connect(adapter: Any, **_: Any) -> _Connection:
        connection = _Connection(server)
        connection.execute(f'CREATE SCHEMA IF NOT EXISTS "{adapter.schema}"')
        connection.execute(f'SET search_path TO "{adapter.schema}", public')
        return connection

    return connect


def test_the_postgres_check_run_twice_leaves_a_users_orders_table(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    server = _Server()
    ddl = "; ".join(f"CREATE TABLE {table} (k INTEGER)" for table in _TABLES)
    adapter = postgresql.PostgreSQLAdapter
    monkeypatch.setattr(equivalence, "_generate_tpch", lambda *_: (tmp_path, SimpleNamespace(), SimpleNamespace()))
    monkeypatch.setattr(adapter, "create_connection", _connect(server))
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
    monkeypatch.setattr(adapter, "create_connection", _connect(server))
    monkeypatch.setattr(adapter, "_create_schema_with_tuning", lambda *_, **__: "CREATE TABLE orders (k INTEGER)")
    monkeypatch.setattr(adapter, "load_data", fail)

    with pytest.raises(RuntimeError, match="load failed"), equivalence.postgres_with_tpch(0.01, tmp_path):
        pass


def _sample(monkeypatch: pytest.MonkeyPatch, tmp_path: Any, server: _Server, compare: Any) -> int:
    adapter = postgresql.PostgreSQLAdapter
    benchmark = SimpleNamespace(get_implemented_queries=lambda: ["1"])
    monkeypatch.setattr(equivalence, "_generate_tpch", lambda *_: (tmp_path, benchmark, SimpleNamespace()))
    monkeypatch.setattr(adapter, "create_connection", _connect(server))
    monkeypatch.setattr(adapter, "_create_schema_with_tuning", lambda *_, **__: "CREATE TABLE orders (k INTEGER)")
    monkeypatch.setattr(adapter, "load_data", lambda *_: (dict.fromkeys(_TABLES, 1), 0.0, None))
    monkeypatch.setattr(equivalence, "find_postgres_divergences", compare)
    return equivalence.run_postgres_sample()


def _divergence(*_: Any) -> list[Any]:
    return [equivalence.Divergence(1, 1, "rows differ")]


@pytest.mark.parametrize("failure", [None, psycopg.OperationalError("server closed the connection")])
def test_a_failed_schema_drop_does_not_change_the_verdict(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, failure: Exception | None
) -> None:
    server = _Server()
    server.drop_error = failure

    assert _sample(monkeypatch, tmp_path, server, _divergence) == 1


def test_a_connection_lost_while_comparing_is_not_a_skip(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    def lost(*_: Any) -> list[Any]:
        raise psycopg.OperationalError("statement timeout")

    with pytest.raises(psycopg.OperationalError):
        _sample(monkeypatch, tmp_path, _Server(), lost)


def test_an_unreachable_server_skips(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    def refuse(*_: Any, **__: Any) -> None:
        raise psycopg.OperationalError("connection refused")

    monkeypatch.setattr(equivalence, "_generate_tpch", lambda *_: (tmp_path, SimpleNamespace(), SimpleNamespace()))
    monkeypatch.setattr(postgresql.PostgreSQLAdapter, "create_connection", refuse)

    assert equivalence.run_postgres_sample() == 0
