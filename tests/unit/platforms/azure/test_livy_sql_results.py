from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from benchbox.core.results.timer_scope import EXCLUSION_DEPTH
from benchbox.platforms.azure import spark_execution_utils
from benchbox.platforms.base.connection_wrappers import PlatformAdapterConnection
from tests.unit.platforms.test_managed_spark_upload_registration import _build
from tests.utilities.spark_row_counts import livy_sql_output

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]

BOTH_ADAPTERS = pytest.mark.parametrize("connect", ["fabric-spark", "synapse-spark"], indirect=True)

LIMIT_KEY = "livy.rsc.sql.num-rows"
PROBE = "SELECT id FROM range(1001)"
QUERY = "SELECT * FROM supplier"
COLUMNS = ["s_suppkey", "s_name"]
SUPPLIERS = [[key, f"Supplier#{key}"] for key in range(1048)]


class LivyService:
    def __init__(self) -> None:
        self.honours_limit = True
        self.flags_truncation = False
        self.limit = 1000
        self.conf: dict[str, str] = {}
        self.codes: list[str] = []
        self.sessions = 0
        self.session_state = "idle"
        self.columns = COLUMNS
        self.rows: list[list[Any]] = []
        self.output: dict[str, Any] | None = None
        self.probe_output: dict[str, Any] | None = None

    def create_session(self, conf: dict[str, str]) -> dict[str, Any]:
        self.conf = conf
        self.sessions += 1
        self.session_state = "idle"
        if self.honours_limit:
            self.limit = int(conf.get(LIMIT_KEY, 1000))
        return self.session()

    def session(self) -> dict[str, Any]:
        return {"id": 1, "state": self.session_state}

    def submit(self, code: str) -> dict[str, Any]:
        self.codes.append(code)
        return {"id": len(self.codes)}

    def statement(self, number: int) -> dict[str, Any]:
        if self.codes[number - 1] == PROBE:
            output = self.probe_output or self._result(["id"], [[key] for key in range(1001)])
        else:
            output = self.output or self._result(self.columns, self.rows)
        return {"id": number, "state": "available", "output": output}

    def _result(self, columns: list[str], rows: list[list[Any]]) -> dict[str, Any]:
        output = livy_sql_output(columns, rows[: self.limit])
        if self.flags_truncation:
            output["data"]["application/json"]["truncated"] = len(rows) > self.limit
        return output


@pytest.fixture
def server() -> Iterator[tuple[LivyService, str]]:
    service = LivyService()

    class Handler(BaseHTTPRequestHandler):
        def _respond(self, payload: dict[str, Any]) -> None:
            body = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            is_statement = self.path.endswith("/statements")
            self._respond(service.submit(request["code"]) if is_statement else service.create_session(request["conf"]))

        def do_GET(self) -> None:
            number = self.path.rsplit("/", 1)[-1]
            self._respond(service.statement(int(number)) if "/statements/" in self.path else service.session())

        def do_DELETE(self) -> None:
            self._respond({})

        def log_message(self, *args: Any) -> None:
            pass

    http_server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=http_server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    try:
        yield service, f"http://127.0.0.1:{http_server.server_address[1]}/sessions"
    finally:
        http_server.shutdown()
        http_server.server_close()
        thread.join(timeout=5)


@pytest.fixture
def service(server: tuple[LivyService, str]) -> LivyService:
    return server[0]


@pytest.fixture
def connect(request: pytest.FixtureRequest, server: tuple[LivyService, str], monkeypatch: pytest.MonkeyPatch) -> Any:
    platform = getattr(request, "param", "fabric-spark")

    def _connect(**arguments: Any) -> Any:
        adapter = _build(platform, monkeypatch, livy_endpoint=server[1], **arguments)
        monkeypatch.setattr(adapter, "_get_headers", dict)
        return adapter

    return _connect


@BOTH_ADAPTERS
def test_query_reports_the_rows_livy_returned(connect, service):
    service.rows = SUPPLIERS[:3]

    result = connect().execute_query(None, QUERY, "Q1")

    assert (result["status"], result["error"]) == ("SUCCESS", None)
    assert result["rows_returned"] == 3
    assert result["results"] == SUPPLIERS[:3]
    assert result["columns"] == COLUMNS
    assert result["result_bytes"] > 0


def test_table_count_is_read_from_the_same_result(connect, service):
    service.columns, service.rows = ["row_count"], [[60175]]

    assert connect()._count_registered_tables(None, ["lineitem"]) == {"lineitem": 60175}


@BOTH_ADAPTERS
@pytest.mark.parametrize("rows", [1000, 1048])
def test_result_at_or_above_the_default_limit_is_complete_when_the_check_passed(connect, service, rows):
    service.rows = SUPPLIERS[:rows]

    cursor = PlatformAdapterConnection(None, connect()).execute(QUERY)

    assert cursor.platform_result["error"] is None
    assert cursor.row_count() == rows
    assert service.codes == [PROBE, QUERY]


@pytest.mark.parametrize(("limit", "rows"), [(1000, 1000), (700, 1048)])
def test_result_at_the_limit_the_check_found_is_refused(connect, service, limit, rows):
    service.honours_limit = False
    service.limit = limit
    service.rows = SUPPLIERS[:rows]

    result = connect().execute_query(None, QUERY, "Q11")

    assert (result["status"], result["rows_returned"]) == ("FAILED", 0)
    assert f"result of query Q11 may be cut off: Livy returned {limit:,} rows" in result["error"]
    assert f"a check that asked for 1,001 rows got {limit:,}" in result["error"]


@pytest.mark.parametrize(
    ("probe_output", "reason"),
    [
        ({"status": "error", "evalue": "range is disabled"}, "range is disabled"),
        ({"status": "ok", "data": {"text/plain": ""}}, "Could not read the row limit check"),
        (livy_sql_output(["id"], []), "asked for 1,001 rows got 0"),
    ],
)
def test_result_at_the_default_limit_is_refused_when_the_check_failed(connect, service, probe_output, reason):
    service.probe_output = probe_output
    service.rows = SUPPLIERS[:1000]
    adapter = connect()

    refused = adapter.execute_query(None, QUERY, "Q11")
    service.rows = SUPPLIERS[:999]
    accepted = adapter.execute_query(None, QUERY, "Q12")
    service.rows = []
    empty = adapter.execute_query(None, QUERY, "Q13")

    assert refused["status"] == "FAILED"
    assert "may be cut off: Livy returned 1,000 rows" in refused["error"]
    assert reason in refused["error"]
    assert (accepted["status"], accepted["rows_returned"]) == ("SUCCESS", 999)
    assert (empty["status"], empty["rows_returned"]) == ("SUCCESS", 0)


def test_the_check_runs_once_per_session_and_outside_the_query_timer(connect, service, monkeypatch):
    service.rows = SUPPLIERS[:3]
    adapter = connect()
    submitted: list[tuple[str, bool]] = []
    post = spark_execution_utils.livy_post

    def recording_post(url: str, **kwargs: Any) -> Any:
        if url.endswith("/statements"):
            submitted.append((kwargs["json"]["code"], EXCLUSION_DEPTH.get() > 0))
        return post(url, **kwargs)

    monkeypatch.setattr(spark_execution_utils, "livy_post", recording_post)

    first = adapter.execute_query(None, QUERY, "Q1")
    adapter.execute_query(None, QUERY, "Q2")
    adapter._run_spark_ddl("CREATE TABLE t (a INT)")

    assert submitted == [(PROBE, True), (QUERY, False), (QUERY, False), ("CREATE TABLE t (a INT)", False)]
    assert first["request_count"] == 1
    assert adapter._query_count == 3


@BOTH_ADAPTERS
def test_a_recreated_session_is_checked_again(connect, service):
    service.rows = SUPPLIERS[:1000]
    adapter = connect()
    before = adapter.execute_query(None, QUERY, "Q1")
    service.session_state = "dead"
    service.honours_limit = False
    service.limit = 1000

    after = adapter.execute_query(None, QUERY, "Q2")

    assert service.sessions == 2
    assert service.codes == [PROBE, QUERY, PROBE, QUERY]
    assert (before["status"], after["status"]) == ("SUCCESS", "FAILED")


def test_an_attached_session_is_checked(connect, service):
    service.rows = SUPPLIERS[:1000]
    adapter = connect()
    adapter._session_id = 1

    result = adapter.execute_query(None, QUERY, "Q1")

    assert service.sessions == 0
    assert service.codes == [PROBE, QUERY]
    assert "a check that asked for 1,001 rows got 1,000" in result["error"]


def test_result_marked_truncated_is_refused_whatever_its_size(connect, service):
    service.flags_truncation = True
    service.rows = SUPPLIERS
    adapter = connect()
    adapter._ready_session()
    service.limit = 700

    result = adapter.execute_query(None, QUERY, "Q11")

    assert result["status"] == "FAILED"
    assert "may be cut off: Livy returned 700 rows and marked them as truncated" in result["error"]


@BOTH_ADAPTERS
def test_a_limit_set_by_the_user_is_kept_and_checked(connect, service):
    service.rows = SUPPLIERS

    result = connect(spark_config={LIMIT_KEY: "1040"}).execute_query(None, QUERY, "Q11")

    assert service.conf[LIMIT_KEY] == "1040"
    assert result["status"] == "FAILED"
    assert f"Livy returned 1,040 rows and that is the limit set with {LIMIT_KEY}" in result["error"]


@pytest.mark.parametrize("data", [{"text/plain": ""}, {"application/json": {"schema": {"fields": []}}}, None])
def test_output_without_rows_is_an_error_not_zero_rows(connect, service, data):
    service.output = {"status": "ok", "data": data}

    result = connect().execute_query(None, QUERY, "Q1")

    assert result["status"] == "FAILED"
    assert "Could not read the result of query Q1" in result["error"]


@pytest.mark.parametrize(
    ("statement", "columns", "rows"),
    [
        ("CREATE TABLE t (a INT) USING PARQUET", [], []),
        ("SET spark.sql.shuffle.partitions=8", ["key", "value"], [["spark.sql.shuffle.partitions", "8"]]),
    ],
)
def test_statements_with_few_or_no_rows_succeed(connect, service, statement, columns, rows):
    service.columns, service.rows = columns, rows

    result = connect().execute_query(None, statement, "setup")

    assert (result["status"], result["rows_returned"]) == ("SUCCESS", len(rows))
    assert result["columns"] == columns


@BOTH_ADAPTERS
def test_a_failed_csv_row_count_names_the_table(connect, service):
    service.output = {"status": "error", "evalue": "Malformed records are detected in record parsing."}

    with pytest.raises(RuntimeError, match="row count failed for 'lineitem'.*Malformed records"):
        connect()._count_registered_tables(None, ["lineitem"])
