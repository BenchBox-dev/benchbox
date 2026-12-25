from __future__ import annotations

import io
import json
import logging
import re
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from benchbox.platforms import stream_load_labels
from benchbox.platforms.doris import DorisAdapter
from benchbox.platforms.doris_tpcdi import DorisTPCDIHooks
from benchbox.platforms.starrocks import _dependencies
from benchbox.platforms.starrocks.stream_load import StreamLoadTarget, stream_load

pytestmark = [pytest.mark.unit, pytest.mark.fast]

LOGGER = logging.getLogger(__name__)
TARGET = StreamLoadTarget("sr-host", 8040, "bench", "root", "pw", 9030)
DORIS_URL = "http://localhost:8030/api/bench/t/_stream_load"


class _ConnectionError(Exception):
    pass


class _Timeout(Exception):
    pass


class _SqlError(Exception):
    pass


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    now = [0.0]

    def sleep(seconds):
        now[0] += seconds

    fake = SimpleNamespace(monotonic=lambda: now[0], sleep=sleep)
    monkeypatch.setattr(stream_load_labels, "time", fake)
    monkeypatch.setattr("benchbox.platforms.doris.time", SimpleNamespace(sleep=lambda _s: None))
    monkeypatch.setattr("benchbox.platforms.starrocks.stream_load._sleep", lambda _s: None)
    return now


class _Server:
    def __init__(self, *faults):
        self.faults = list(faults)
        self.labels: list[str] = []
        self.states: dict[str, list[str]] = {}
        self.stored: list[bytes] = []
        self.rows: dict[str, int] = {}

    def state(self, label):
        states = self.states.get(label)
        if not states:
            return "UNKNOWN"
        return states.pop(0) if len(states) > 1 else states[0]

    def put(self, label, body):
        self.labels.append(label)
        fault = self.faults.pop(0) if self.faults else None
        if fault == "refused":
            raise _ConnectionError("refused")
        if fault == "http500":
            return SimpleNamespace(status_code=500, text="boom", headers={}, json=dict)
        if label in self.states and self.states[label] != ["ABORTED"]:
            return _response({"Status": "Label Already Exists", "Label": label, "TxnId": -1})
        if fault == "aborted":
            self.states[label] = ["ABORTED"]
            return _response({"Status": "Fail", "Label": label, "Message": "bad data"})
        self.stored.append(body)
        self.rows[label] = body.count(b"\n")
        self.states[label] = ["VISIBLE"]
        answer = {"Status": "Success", "Label": label, "TxnId": 7, "NumberLoadedRows": self.rows[label]}
        if fault in ("lost", "lost-timeout"):
            raise (_Timeout if fault == "lost-timeout" else _ConnectionError)("lost after commit")
        if isinstance(fault, tuple):
            self.states[label] = list(fault[1:])
            answer["Status"] = "Publish Timeout"
        return _response(answer)


def _response(body):
    return SimpleNamespace(status_code=200, text=json.dumps(body), headers={}, json=lambda: body)


class _DorisRequests:
    exceptions = SimpleNamespace(ConnectionError=_ConnectionError, Timeout=_Timeout, RequestException=_ConnectionError)

    def __init__(self, server, unreadable_states=0):
        self.server = server
        self.unreadable_states = unreadable_states

    def put(self, url, data, headers, **kwargs):
        if hasattr(data, "read"):
            data = data.read()
        elif not isinstance(data, bytes):
            data = b"".join(data)
        return self.server.put(headers["label"], data)

    def get(self, url, params, **kwargs):
        assert url == "http://localhost:8030/api/bench/get_load_state"
        if self.unreadable_states:
            self.unreadable_states -= 1
            raise _ConnectionError("state unavailable")
        return _response({"data": self.server.state(params["label"])})


@pytest.fixture
def doris(monkeypatch):
    def install(*faults, unreadable_states=0, **config):
        server = _Server(*faults)
        monkeypatch.setattr("benchbox.platforms.doris._requests", _DorisRequests(server, unreadable_states))
        return DorisAdapter(host="localhost", database="bench", **config), server

    return install


def _doris_load(adapter, data, **headers):
    headers = {"format": "csv", "max_filter_ratio": "0", **headers}
    response = adapter._stream_load_put(DORIS_URL, data, headers)
    return adapter._handle_stream_load_response(response, context="Stream Load")["NumberLoadedRows"]


class _Sql:
    Error = _SqlError

    def __init__(self, server, transaction_states=(), failures=0):
        self.server = server
        self.transaction_states = list(transaction_states)
        self.failures = failures
        self.queries: list[tuple] = []

    def connect(self, **kwargs):
        assert kwargs["port"] == 9030
        if self.failures:
            self.failures -= 1
            raise _SqlError("unavailable")
        return SimpleNamespace(cursor=self.cursor, close=lambda: None)

    def cursor(self):
        cursor = SimpleNamespace(close=lambda: None, description=[], rows=[])

        def execute(sql, parameters):
            self.queries.append((sql, parameters))
            if sql.startswith("SHOW TRANSACTION"):
                state = self.transaction_states.pop(0) if len(self.transaction_states) > 1 else None
                cursor.description = [("TransactionStatus",)]
                cursor.rows = [(state or self.transaction_states[0],)]
                return
            label = parameters[1]
            cursor.description = [("STATE",), ("SINK_ROWS",)]
            if label not in self.server.states:
                cursor.rows = []
                return
            state = self.server.state(label)
            state = {"VISIBLE": "FINISHED", "ABORTED": "CANCELLED"}.get(state, state)
            cursor.rows = [(state, self.server.rows.get(label, -1))]

        cursor.execute = execute
        cursor.fetchall = lambda: cursor.rows
        return cursor


@pytest.fixture
def starrocks(monkeypatch):
    def install(*faults, **sql_options):
        server = _Server(*faults)
        requests = SimpleNamespace(
            ConnectionError=_ConnectionError,
            Timeout=_Timeout,
            put=lambda url, headers, data, timeout: server.put(headers["label"], b"".join(data)),
        )
        sql = _Sql(server, **sql_options)
        monkeypatch.setattr(_dependencies, "requests", requests)
        monkeypatch.setattr(_dependencies, "pymysql", sql)
        return server, sql

    return install


def _starrocks_load(data=b"1\n2\n3\n"):
    return stream_load(TARGET, "t", {"format": "CSV"}, lambda: iter([data]), LOGGER)


def test_labels_are_unique_and_within_the_server_rules():
    labels = {stream_load_labels.new_label("schema.a table" * 20) for _ in range(50)}
    assert len(labels) == 50
    assert all(re.fullmatch(r"[-_A-Za-z0-9]{1,128}", label) for label in labels)


class TestDoris:
    def test_each_load_has_its_own_label_and_retries_reuse_it(self, doris):
        adapter, server = doris("refused")
        headers = {"format": "csv"}
        adapter._stream_load_put(DORIS_URL, b"1\n", headers)
        adapter._stream_load_put(DORIS_URL, b"1\n", headers)
        assert server.labels[0] == server.labels[1] != server.labels[2]
        assert "label" not in headers

    @pytest.mark.parametrize("fault", ["lost", "lost-timeout"])
    def test_lost_answer_after_commit_loads_once_and_reports_the_rows(self, doris, fault):
        adapter, server = doris(fault)
        assert _doris_load(adapter, b"1\n2\n3\n") == 3
        assert server.stored == [b"1\n2\n3\n"]

    @pytest.mark.parametrize(
        "data, headers, rows",
        [
            (lambda: contextmanager(lambda: (yield io.BytesIO(b"h\n1\n2")))(), {"skip_lines": "1"}, 2),
            (lambda: contextmanager(lambda: (yield iter([b"1\n2", b"\n3\n"])))(), {}, 3),
            (b'1|"a\nb"\n2|c\n', {"enclose": '"', "column_separator": "|"}, 2),
            (b'1\x01"a\nb"\n', {"enclose": '"', "column_separator": "\\x01"}, 1),
        ],
    )
    def test_row_count_of_an_already_visible_load(self, doris, data, headers, rows):
        adapter, _ = doris("lost")
        assert _doris_load(adapter, data, **headers) == rows

    def test_row_count_of_an_already_visible_parquet_load(self, doris):
        pa = pytest.importorskip("pyarrow")
        import pyarrow.parquet as pq

        buffer = io.BytesIO()
        pq.write_table(pa.table({"id": [1, 2, 3, 4]}), buffer)
        adapter, _ = doris("lost")
        assert _doris_load(adapter, buffer.getvalue(), format="parquet") == 4

    def test_visible_load_with_possible_filtering_has_no_reportable_count(self, doris):
        adapter, server = doris("lost", stream_load_max_filter_ratio="0.1")
        with pytest.raises(RuntimeError, match="keeps no row count"):
            _doris_load(adapter, b"1\n", max_filter_ratio="0.1")
        assert len(server.stored) == 1

    def test_existing_label_waits_until_the_rows_are_readable(self, doris, clock):
        adapter, server = doris()
        server.states["mine"] = ["PREPARE", "COMMITTED", "VISIBLE"]
        assert _doris_load(adapter, b"1\n", label="mine") == 1
        assert clock[0] > 0
        assert server.stored == []

    def test_aborted_earlier_attempt_is_sent_again(self, doris):
        adapter, server = doris()
        server.states["mine"] = ["PREPARE", "ABORTED"]
        assert _doris_load(adapter, b"1\n", label="mine") == 1
        assert server.stored == [b"1\n"]
        assert server.labels == ["mine", "mine"]

    @pytest.mark.parametrize("faults", [("lost",), (("publish-timeout", "COMMITTED", "VISIBLE"),)])
    def test_tpcdi_stream_load_stores_a_file_once(self, doris, tmp_path, faults):
        adapter, server = doris(*faults)
        staged = tmp_path / "staged.csv"
        staged.write_bytes(b"1\n2\n")
        DorisTPCDIHooks(adapter).stream_load("DimTrade", {"format": "csv"}, str(staged))
        assert server.stored == [b"1\n2\n"]
        assert len(set(server.labels)) == 1

    def test_publish_timeout_waits_for_visibility(self, doris, clock):
        adapter, _ = doris(("publish-timeout", "COMMITTED", "COMMITTED", "VISIBLE"), unreadable_states=1)
        assert _doris_load(adapter, b"1\n2\n") == 2
        assert clock[0] > 0

    @pytest.mark.parametrize(
        "final, message",
        [("ABORTED", "aborted after Publish Timeout"), ("COMMITTED", "not visible after 600s")],
    )
    def test_publish_timeout_that_never_becomes_visible_fails(self, doris, final, message):
        adapter, _ = doris(("publish-timeout", final))
        with pytest.raises(RuntimeError, match=message):
            _doris_load(adapter, b"1\n")


class TestStarRocks:
    @pytest.mark.parametrize("fault", ["lost", "lost-timeout"])
    def test_lost_answer_after_commit_is_not_sent_again(self, starrocks, fault):
        server, _ = starrocks(fault)
        assert _starrocks_load() == 3
        assert len(server.labels) == 1

    @pytest.mark.parametrize("fault", ["refused", "http500", "aborted"])
    def test_retry_reuses_the_label_when_nothing_was_loaded(self, starrocks, fault):
        server, _ = starrocks("http500" if fault == "aborted" else fault)
        if fault == "aborted":
            server.faults.append("refused")
        assert _starrocks_load() == 3
        assert len(set(server.labels)) == 1
        assert len(server.stored) == 1

    def test_cancelled_record_allows_the_same_label_again(self, starrocks):
        server, _ = starrocks("http500")
        server.states["mine"] = ["ABORTED"]
        rows = stream_load(TARGET, "t", {"label": "mine"}, lambda: iter([b"1\n"]), LOGGER)
        assert rows == 1
        assert server.labels == ["mine", "mine"]

    def test_lost_answer_waits_for_a_committed_load(self, starrocks, clock):
        server, _ = starrocks("http500")
        server.states["mine"] = ["BEFORE_LOAD", "LOADING", "VISIBLE"]
        server.rows["mine"] = 5
        assert stream_load(TARGET, "t", {"label": "mine"}, lambda: iter([b"1\n"]), LOGGER) == 5
        assert clock[0] > 0
        assert server.labels == ["mine"]

    def test_existing_label_with_a_record_reports_the_server_count(self, starrocks):
        server, _ = starrocks()
        server.states["mine"] = ["VISIBLE"]
        server.rows["mine"] = 9
        assert stream_load(TARGET, "t", {"label": "mine"}, lambda: iter([b"1\n"]), LOGGER) == 9
        assert server.stored == []

    @pytest.mark.parametrize(
        "data, headers, rows",
        [
            (b"h\n1\n2", {"skip_header": "1"}, 2),
            (b'1,"a\nb"\n2,c\n', {"enclose": '"', "column_separator": ",", "format": "CSV"}, 2),
        ],
    )
    def test_record_without_a_row_count_reports_the_rows_sent(self, starrocks, data, headers, rows):
        server, _ = starrocks()
        server.states["mine"] = ["VISIBLE"]
        server.rows["mine"] = -1
        chunks = lambda: iter([data[:3], data[3:]])
        assert stream_load(TARGET, "t", {**headers, "label": "mine"}, chunks, LOGGER) == rows

    def test_existing_label_without_a_record_fails(self, starrocks):
        server, sql = starrocks()
        server.states["mine"] = ["COMMITTED"]
        sql.server = _Server()
        with pytest.raises(RuntimeError, match="no record shows its load visible"):
            stream_load(TARGET, "t", {"label": "mine"}, lambda: iter([b"1\n"]), LOGGER)
        assert len(server.labels) == 3
        assert server.stored == []

    def test_publish_timeout_waits_for_the_transaction(self, starrocks, clock):
        _, sql = starrocks(("publish-timeout", "COMMITTED"), transaction_states=["COMMITTED", "VISIBLE"])
        assert _starrocks_load() == 3
        assert clock[0] > 0
        assert sql.queries[-1] == ("SHOW TRANSACTION FROM `bench` WHERE id = %s", (7,))

    @pytest.mark.parametrize(
        "final, message",
        [("ABORTED", "aborted after Publish Timeout"), ("COMMITTED", "not visible after 600s")],
    )
    def test_publish_timeout_that_never_becomes_visible_fails(self, starrocks, final, message):
        starrocks(("publish-timeout", "COMMITTED"), transaction_states=[final])
        with pytest.raises(RuntimeError, match=message):
            _starrocks_load()

    def test_unreadable_load_state_is_waited_out(self, starrocks):
        server, _ = starrocks("lost", failures=2)
        assert _starrocks_load() == 3
        assert len(server.labels) == 1

    def test_connection_failures_stop_after_three_attempts(self, starrocks):
        server, _ = starrocks("refused", "refused", "refused")
        with pytest.raises(RuntimeError, match="connection error"):
            _starrocks_load()
        assert len(server.labels) == 3
