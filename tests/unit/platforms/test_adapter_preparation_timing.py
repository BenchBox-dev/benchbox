from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from benchbox.core.results.fetch_mode import EXCLUSION_DEPTH, FETCH_MODE_ARROW, FETCH_MODE_ROWS

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _Scope:
    def __init__(self) -> None:
        self.excluded: dict[str, set[bool]] = {}

    def record(self, step: str) -> None:
        self.excluded.setdefault(step, set()).add(EXCLUSION_DEPTH.get() > 0)

    def spy(self, step: str, function: Any) -> Any:
        def call(*args: Any, **kwargs: Any) -> Any:
            self.record(step)
            return function(*args, **kwargs)

        return call


@pytest.fixture
def scope() -> _Scope:
    return _Scope()


def _cursor_connection(scope: _Scope) -> MagicMock:
    cursor = MagicMock()
    cursor.query_id = "statement-1"
    cursor.data_scanned_in_bytes = 1
    cursor.execute.side_effect = lambda sql, *_args: scope.record("execute") if sql.startswith("SELECT 1") else None
    cursor.fetchall.side_effect = scope.spy("receipt", lambda: [(1,)])
    connection = MagicMock()
    connection.cursor.side_effect = scope.spy("cursor", lambda: cursor)
    connection.autocommit = False
    connection.get_transaction_status.side_effect = scope.spy("transaction status", lambda: 0)
    return connection


@pytest.fixture
def athena():
    modules = {"boto3": MagicMock(), "pyathena": MagicMock(), "pyathena.cursor": MagicMock()}
    with patch.dict("sys.modules", modules):
        from benchbox.platforms.athena import AthenaAdapter

        yield AthenaAdapter(s3_bucket="bucket", aws_access_key_id="t", aws_secret_access_key="t")


@pytest.fixture
def redshift(monkeypatch):
    monkeypatch.setattr("benchbox.platforms.redshift.redshift_connector", MagicMock(), raising=False)
    from benchbox.platforms.redshift import RedshiftAdapter

    return RedshiftAdapter(host="localhost", username="test", password="test")


@pytest.fixture
def trino():
    from benchbox.platforms.trino import TrinoAdapter

    try:
        return TrinoAdapter(host="localhost")
    except ImportError:
        pytest.skip("Trino drivers not installed")


@pytest.fixture
def snowflake():
    from benchbox.platforms.snowflake import SnowflakeAdapter

    with (
        patch("benchbox.platforms.snowflake.snowflake"),
        patch("benchbox.platforms.snowflake.check_platform_dependencies", return_value=(True, [])),
    ):
        yield SnowflakeAdapter(account="a", username="u", password="p")


def test_cedardb_query_rewriting_is_excluded_and_the_request_is_not(scope, monkeypatch) -> None:
    from benchbox.platforms import cedardb

    monkeypatch.setattr("benchbox.platforms.postgresql.psycopg", MagicMock(__version__="3.1.0"))
    with patch("benchbox.security.credentials.CredentialManager.get_platform_credentials", return_value={}):
        adapter = cedardb.CedarDBAdapter()
    monkeypatch.setattr(adapter, "prepare_sql_for_execution", scope.spy("rewrite", lambda sql: f"{sql} rewritten"))
    sent = MagicMock(side_effect=scope.spy("execute", lambda *_args, **_kwargs: {"status": "SUCCESS"}))
    monkeypatch.setattr(cedardb.PostgreSQLAdapter, "execute_query", sent)

    adapter.execute_query(MagicMock(), "SELECT 1", "Q1")

    assert sent.call_args.args[1] == "SELECT 1 rewritten"
    assert scope.excluded == {"rewrite": {True}, "execute": {False}}


def test_hardcharger_session_setup_is_excluded_and_the_request_is_not(scope) -> None:
    from benchbox.platforms.hardcharger import HardchargerAdapter

    adapter = MagicMock(query_timeout=5.0, engine_statements=["SET threads = 1"], _engine_sessions=set())
    adapter._rows.side_effect = scope.spy("session statement", lambda **_kwargs: [])
    adapter.execute_query_with_plan_capture.side_effect = scope.spy("execute", lambda *_args, **_kwargs: {})
    connection = MagicMock()
    connection.adbc_connection.set_options.side_effect = scope.spy("timeout option", lambda **_kwargs: None)

    HardchargerAdapter.execute_query(adapter, connection, "SELECT 1", "Q1")

    assert scope.excluded == {"timeout option": {True}, "session statement": {True}, "execute": {False}}


@pytest.mark.parametrize("name", ["athena", "redshift", "snowflake", "trino"])
def test_cursor_creation_is_excluded_and_the_request_is_not(name, request, scope, monkeypatch) -> None:
    adapter = request.getfixturevalue(name)
    monkeypatch.setattr(adapter, "timing_fields_for", lambda *_args, **_kwargs: {"request_count": 1})

    result = adapter.execute_query(_cursor_connection(scope), "SELECT 1", "Q1", validate_row_count=False)

    assert result["status"] == "SUCCESS"
    assert scope.excluded["cursor"] == {True}
    assert scope.excluded["execute"] == {False}
    assert scope.excluded["receipt"] == {False}


def test_redshift_transaction_state_lookup_is_excluded(redshift, scope, monkeypatch) -> None:
    monkeypatch.setattr(redshift, "timing_fields_for", lambda *_args, **_kwargs: {"request_count": 1})

    redshift.execute_query(_cursor_connection(scope), "SELECT 1", "Q1", validate_row_count=False)

    assert scope.excluded["transaction status"] == {True}


@pytest.mark.parametrize("fetch_mode", [FETCH_MODE_ROWS, FETCH_MODE_ARROW])
def test_duckdb_query_text_and_connection_cleanup_are_excluded(fetch_mode, scope, monkeypatch) -> None:
    duckdb = pytest.importorskip("duckdb")
    from benchbox.platforms import duckdb as module

    for name in ("duckdb_query_text", "finish_unfinished_result"):
        monkeypatch.setattr(module, name, scope.spy(name, getattr(module, name)))
    monkeypatch.setattr(module, "duckdb_relation_arrow_supported", lambda _version: True)
    monkeypatch.setattr(module, "fetch_result", scope.spy("receipt", module.fetch_result))

    result = module.DuckDBAdapter(database_path=":memory:", fetch_mode=fetch_mode).execute_query(
        duckdb.connect(), "SELECT 1 AS a", "Q1", validate_row_count=False
    )

    assert result["status"] == "SUCCESS", result
    assert scope.excluded["duckdb_query_text"] == {True}
    assert scope.excluded.get("finish_unfinished_result") == ({True} if fetch_mode == FETCH_MODE_ARROW else None)
    assert scope.excluded["receipt"] == {False}


@pytest.mark.usefixtures("chdb_probe_satisfied")
def test_clickhouse_workload_preparation_is_excluded(scope, monkeypatch) -> None:
    from benchbox.platforms.clickhouse import workload
    from benchbox.platforms.clickhouse_server import ClickHouseServerAdapter

    steps = (
        "user_statement_settings",
        "required_statement_settings",
        "rewrite_query_for_clickhouse",
        "prepare_clickhouse_statements",
        "require_attached_settings",
    )
    for name in steps:
        monkeypatch.setattr(workload, name, scope.spy(name, getattr(workload, name)))
    adapter = ClickHouseServerAdapter()
    monkeypatch.setattr(adapter, "timing_fields_for", lambda *_args, **_kwargs: {"request_count": 1})
    connection = MagicMock(spec=["execute"])
    connection.execute.side_effect = scope.spy("execute", lambda *_args, **_kwargs: [(1,)])

    result = adapter.execute_query(connection, "SELECT 1", "Q1", validate_row_count=False)

    assert result["status"] == "SUCCESS", result
    assert {step: scope.excluded[step] for step in steps} == dict.fromkeys(steps, {True})
    assert scope.excluded["execute"] == {False}
