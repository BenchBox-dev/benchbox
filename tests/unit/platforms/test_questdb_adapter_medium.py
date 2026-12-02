import http.server
import json
import socket
import threading
import urllib.parse
from unittest.mock import Mock, patch

import pytest

import benchbox.platforms.questdb as questdb_module
from benchbox.platforms.questdb import QuestDBAdapter

_REAL_ILP_TIMESTAMP_COLUMNS = QuestDBAdapter._ilp_timestamp_columns

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


@pytest.fixture(autouse=True)
def _no_ilp_timestamp_columns(monkeypatch):
    monkeypatch.setattr(QuestDBAdapter, "_ilp_timestamp_columns", lambda self, table_name, designated: frozenset())


@pytest.fixture()
def questdb_stubs(monkeypatch):
    mock_psycopg = Mock()
    mock_psycopg.__version__ = "3.1.0"

    monkeypatch.setattr(questdb_module, "psycopg", mock_psycopg)

    return mock_psycopg


class TestQuestDBAdapter:
    def _ilp_chunked_load(self, tmp_path, landed_rows):
        files = []
        for index in (1, 2):
            data_file = tmp_path / f"region.tbl.{index}"
            data_file.write_text("1|AFRICA|c1|\n2|ASIA|c2|\n3|EUROPE|c3|\n", encoding="utf-8")
            files.append(data_file)

        received: list[bytes] = []
        connections: list[int] = []
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.bind(("127.0.0.1", 0))
        server.listen(4)
        server.settimeout(0.05)
        stop = threading.Event()

        def _serve():
            while True:
                try:
                    conn, _ = server.accept()
                except TimeoutError:
                    if stop.is_set():
                        return
                    continue
                except OSError:
                    return
                connections.append(1)
                with conn:
                    while chunk := conn.recv(4096):
                        received.append(chunk)

        thread = threading.Thread(target=_serve)
        thread.start()
        counts = iter(landed_rows)
        response = Mock()
        response.json.side_effect = lambda: {"dataset": [[next(counts)]]}
        try:
            adapter = QuestDBAdapter(host="localhost", loading_method="ilp")
            adapter.ilp_host = "127.0.0.1"
            adapter.ilp_port = server.getsockname()[1]
            benchmark = Mock()
            benchmark.tables = {"region": [str(f) for f in files]}
            benchmark.csv_delimiter = "|"
            benchmark.csv_has_header = False
            benchmark.csv_normalize_booleans = None
            with (
                patch.object(adapter, "_get_table_columns", return_value=["r_regionkey", "r_name", "r_comment"]),
                patch.object(questdb_module, "_http_get", return_value=response),
                patch.object(questdb_module, "_ILP_VERIFY_TIMEOUT_SECONDS", 0.0),
            ):
                try:
                    return adapter.load_data(benchmark, Mock(), tmp_path), connections, received
                finally:
                    stop.set()
                    server.close()
                    thread.join(timeout=10)
        finally:
            server.close()

    def test_ilp_chunked_table_uses_one_connection_and_checks_count(self, questdb_stubs, tmp_path):
        (stats, _, _), connections, received = self._ilp_chunked_load(tmp_path, [0, 6])

        assert len(connections) == 1
        assert stats["region"] == 6
        assert len(b"".join(received).decode().splitlines()) == 6

    def test_ilp_load_fails_when_fewer_rows_land_than_were_sent(self, questdb_stubs, tmp_path):
        with pytest.raises(RuntimeError, match="lost rows: sent 6, table holds 4"):
            self._ilp_chunked_load(tmp_path, [0, 4, 4, 4])

    LINEITEM_TYPES = {
        "l_orderkey": "LONG",
        "l_shipdate": "TIMESTAMP",
        "l_commitdate": "TIMESTAMP",
        "l_receiptdate": "TIMESTAMP",
        "l_comment": "VARCHAR",
    }

    def _lineitem_load(self, tmp_path, rows):
        data_file = tmp_path / "lineitem.tbl"
        data_file.write_text("".join(rows), encoding="utf-8")
        received: list[str] = []
        rejected: list[str] = []
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        server.settimeout(0.05)
        stop = threading.Event()
        count_queries: list[str] = []

        def _serve():
            while True:
                try:
                    conn, _ = server.accept()
                    break
                except TimeoutError:
                    if stop.is_set():
                        return
                except OSError:
                    return
            conn.settimeout(None)
            with conn:
                buffer = b""
                while chunk := conn.recv(4096):
                    buffer += chunk
                for line in buffer.decode().splitlines():
                    if 'l_commitdate="' in line or 'l_receiptdate="' in line:
                        rejected.append(line)
                    else:
                        received.append(line)

        thread = threading.Thread(target=_serve)
        thread.start()

        def fake_get(url, params=None, **kwargs):
            response = Mock()
            if params["query"].startswith("SHOW COLUMNS"):
                response.json.return_value = {"dataset": [[k, v, "false"] for k, v in self.LINEITEM_TYPES.items()]}
            else:
                count_queries.append(params["query"])
                if len(count_queries) > 1:
                    thread.join(timeout=10)
                response.json.return_value = {"dataset": [[len(received)]]}
            return response

        try:
            adapter = QuestDBAdapter(host="localhost", loading_method="ilp")
            adapter.ilp_host = "127.0.0.1"
            adapter.ilp_port = server.getsockname()[1]
            benchmark = Mock()
            benchmark.tables = {"lineitem": str(data_file)}
            benchmark.csv_delimiter = "|"
            benchmark.csv_has_header = False
            benchmark.csv_normalize_booleans = None
            with (
                patch.object(QuestDBAdapter, "_ilp_timestamp_columns", _REAL_ILP_TIMESTAMP_COLUMNS),
                patch.object(questdb_module, "_http_get", side_effect=fake_get),
                patch.object(questdb_module, "_ILP_VERIFY_TIMEOUT_SECONDS", 0.0),
            ):
                result = adapter.load_data(benchmark, Mock(), tmp_path)
        finally:
            stop.set()
            thread.join(timeout=10)
            server.close()
        return result, received, rejected

    @pytest.fixture
    def loopback_questdb(self):
        captured = {"imports": []}

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = json.dumps({"dataset": [["a"], ["b"], ["c"]]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                captured["imports"].append(self.rfile.read(int(self.headers["Content-Length"])))
                body = b"| Rows imported | 2 |"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                return

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield server.server_address[1], captured
        finally:
            server.shutdown()
            thread.join(timeout=10)
            server.server_close()

    @pytest.fixture
    def schema_loopback(self, request):
        captured = {"imports": []}

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)["query"][0]
                dataset = (
                    [["d", "DATE"], ["ts", "TIMESTAMP"]]
                    if '"lineitem"' in query or '"events"' in query
                    else [["x", "INT"], ["d", "DATE"]]
                )
                body = json.dumps({"dataset": dataset}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                captured["imports"].append(self.rfile.read(int(self.headers["Content-Length"])))
                body = b"| Rows imported | 2 |"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                return

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        request.addfinalizer(lambda: (server.shutdown(), thread.join(timeout=10), server.server_close()))
        return server.server_address[1], captured
