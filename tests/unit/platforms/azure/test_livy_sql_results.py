from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from benchbox.platforms.base.connection_wrappers import PlatformAdapterConnection
from tests.unit.platforms.test_managed_spark_upload_registration import ADAPTERS, _build
from tests.utilities.spark_row_counts import livy_sql_output

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]

LIMIT_KEY = "livy.rsc.sql.num-rows"
SUPPLIERS = [[key, f"Supplier#{key}"] for key in range(1048)]


class LivyService:
    def __init__(self, *, honours_limit: bool = True, flags_truncation: bool = False) -> None:
        self.honours_limit = honours_limit
        self.flags_truncation = flags_truncation
        self.limit = 1000
        self.conf: dict[str, str] = {}
        self.codes: list[str] = []
        self.columns: list[str] = []
        self.rows: list[list[Any]] = []
        self.output: dict[str, Any] | None = None

    def post(self, url: str, json: dict[str, Any], **kwargs: Any) -> Any:
        if url.endswith("/statements"):
            self.codes.append(json["code"])
            return self._respond({"id": len(self.codes)})
        self.conf = json["conf"]
        if self.honours_limit:
            self.limit = int(self.conf.get(LIMIT_KEY, 1000))
        return self._respond({"id": 1, "state": "idle"})

    def get(self, url: str, **kwargs: Any) -> Any:
        if "/statements/" not in url:
            return self._respond({"id": 1, "state": "idle"})
        output = self.output or livy_sql_output(self.columns, self.rows[: self.limit])
        if self.flags_truncation:
            output["data"]["application/json"]["truncated"] = len(self.rows) > self.limit
        return self._respond({"id": 1, "state": "available", "output": output})

    @staticmethod
    def _respond(payload: dict[str, Any]) -> Any:
        return SimpleNamespace(status_code=200, text="", json=lambda: payload)


@pytest.fixture(params=["fabric-spark", "synapse-spark"])
def connect(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Any:
    def _connect(service: LivyService, **arguments: Any) -> Any:
        adapter = _build(request.param, monkeypatch, **arguments)
        adapter._get_headers = dict
        requests = MagicMock(get=service.get, post=service.post)
        for module in (ADAPTERS[request.param][0], "azure.spark_execution_utils"):
            monkeypatch.setattr(f"benchbox.platforms.{module}.requests", requests)
        return adapter

    return _connect


def test_query_reports_the_rows_livy_returned(connect):
    service = LivyService()
    service.columns, service.rows = ["s_suppkey", "s_name"], SUPPLIERS[:3]
    adapter = connect(service)

    result = adapter.execute_query(None, "SELECT * FROM supplier", "Q1")

    assert (result["status"], result["error"]) == ("SUCCESS", None)
    assert result["rows_returned"] == 3
    assert result["results"] == SUPPLIERS[:3]
    assert result["columns"] == ["s_suppkey", "s_name"]
    assert result["result_bytes"] > 0


def test_table_count_is_read_from_the_same_result(connect):
    service = LivyService()
    service.columns, service.rows = ["row_count"], [[60175]]

    assert connect(service)._count_registered_tables(None, ["lineitem"]) == {"lineitem": 60175}


def test_result_above_the_default_limit_is_complete(connect):
    service = LivyService()
    service.columns, service.rows = ["s_suppkey", "s_name"], SUPPLIERS
    adapter = connect(service)

    cursor = PlatformAdapterConnection(None, adapter).execute("SELECT * FROM supplier")

    assert cursor.row_count() == len(SUPPLIERS)
    assert service.codes == ["SELECT * FROM supplier"]


@pytest.mark.parametrize("flags_truncation", [False, True])
def test_result_cut_at_the_default_limit_is_refused(connect, flags_truncation):
    service = LivyService(honours_limit=False, flags_truncation=flags_truncation)
    service.columns, service.rows = ["s_suppkey", "s_name"], SUPPLIERS

    result = connect(service).execute_query(None, "SELECT * FROM supplier", "Q11")

    assert (result["status"], result["rows_returned"]) == ("FAILED", 0)
    assert "result of query Q11 may be cut off: Livy returned 1,000 rows" in result["error"]


def test_result_marked_truncated_below_the_known_limits_is_refused(connect):
    service = LivyService(flags_truncation=True)
    service.columns, service.rows = ["s_suppkey", "s_name"], SUPPLIERS
    adapter = connect(service)
    adapter._ensure_session()
    service.limit = 700

    result = adapter.execute_query(None, "SELECT * FROM supplier", "Q11")

    assert result["status"] == "FAILED"
    assert "may be cut off: Livy returned 700 rows" in result["error"]


def test_a_limit_set_by_the_user_is_kept_and_checked(connect):
    service = LivyService()
    service.columns, service.rows = ["s_suppkey", "s_name"], SUPPLIERS
    adapter = connect(service, spark_config={LIMIT_KEY: "500"})

    result = adapter.execute_query(None, "SELECT * FROM supplier", "Q11")

    assert service.conf[LIMIT_KEY] == "500"
    assert result["status"] == "FAILED"
    assert "may be cut off: Livy returned 500 rows" in result["error"]


@pytest.mark.parametrize("data", [{"text/plain": ""}, {"application/json": {"schema": {"fields": []}}}, None])
def test_output_without_rows_is_an_error_not_zero_rows(connect, data):
    service = LivyService()
    service.output = {"status": "ok", "data": data}

    result = connect(service).execute_query(None, "SELECT * FROM supplier", "Q1")

    assert result["status"] == "FAILED"
    assert "Could not read the result of query Q1" in result["error"]


@pytest.mark.parametrize(
    ("statement", "columns", "rows"),
    [
        ("CREATE TABLE t (a INT) USING PARQUET", [], []),
        ("SET spark.sql.shuffle.partitions=8", ["key", "value"], [["spark.sql.shuffle.partitions", "8"]]),
        ("SELECT * FROM supplier WHERE false", ["s_suppkey", "s_name"], []),
    ],
)
def test_statements_with_few_or_no_rows_succeed(connect, statement, columns, rows):
    service = LivyService()
    service.columns, service.rows = columns, rows

    result = connect(service).execute_query(None, statement, "setup")

    assert (result["status"], result["rows_returned"]) == ("SUCCESS", len(rows))
    assert result["columns"] == columns
