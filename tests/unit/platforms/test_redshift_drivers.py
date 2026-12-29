from __future__ import annotations

import socketserver
import struct
import threading
from datetime import datetime, timedelta, timezone

import psycopg
import pytest

from benchbox.platforms import redshift
from benchbox.platforms.redshift_history import HISTORY_COLUMNS, HISTORY_LOOKBACK

pytestmark = [pytest.mark.unit, pytest.mark.medium]

SESSION_ID = 9001
BOOL, INT8, INT2, INT4, TEXT, TIMESTAMP = 16, 20, 21, 23, 25, 1114
EPOCH = datetime(2000, 1, 1)
SSL_REQUEST = 80877103
QUERY = "SELECT COUNT(*) FROM orders WHERE o_comment LIKE '%special%  requests%' AND o_clerk <> '100%% sure'"


def _oid(value):
    kinds = {bool: BOOL, int: INT8, datetime: TIMESTAMP}
    return kinds.get(type(value), TEXT)


def _encode(value, is_binary):
    if value is None:
        return struct.pack("!i", -1)
    if not is_binary or isinstance(value, str):
        data = {True: "t", False: "f"}[value].encode() if isinstance(value, bool) else str(value).encode()
    elif isinstance(value, bool):
        data = struct.pack("!?", value)
    elif isinstance(value, datetime):
        data = struct.pack("!q", (value - EPOCH) // timedelta(microseconds=1))
    else:
        data = struct.pack("!q", value)
    return struct.pack("!i", len(data)) + data


def _decode(oid, is_binary, data):
    if not is_binary:
        text = data.decode()
        return datetime.fromisoformat(text) if oid == TIMESTAMP else int(text) if oid in (INT2, INT4, INT8) else text
    number = int.from_bytes(data, "big", signed=True)
    return EPOCH + timedelta(microseconds=number) if oid == TIMESTAMP else number


class _Session(socketserver.StreamRequestHandler):
    def _send(self, kind, body=b""):
        self.wfile.write(kind + struct.pack("!i", len(body) + 4) + body)

    def _read_startup(self):
        length, code = struct.unpack("!ii", self.rfile.read(8))
        self.rfile.read(length - 8)
        return code

    def handle(self):
        while self._read_startup() == SSL_REQUEST:
            self.wfile.write(b"N")
        self._send(b"R", struct.pack("!i", 0))
        for name, value in (("client_encoding", "UTF8"), ("server_version", "8.0.2")):
            self._send(b"S", f"{name}\0{value}\0".encode())
        self._send(b"K", struct.pack("!ii", SESSION_ID, 1))
        self._send(b"Z", b"I")
        prepared, bound = {}, ("", [], [0])
        while (kind := self.rfile.read(1)) and kind != b"X":
            body = self.rfile.read(struct.unpack("!i", self.rfile.read(4))[0] - 4)
            if kind == b"Q":
                rows = self.server.run(body[:-1].decode(), [])
                self._describe(rows)
                self._data(rows, [0])
                self._send(b"Z", b"I")
            elif kind == b"P":
                name, sql, rest = body.split(b"\0", 2)
                count = struct.unpack("!h", rest[:2])[0]
                prepared[name] = (sql.decode(), struct.unpack(f"!{count}i", rest[2 : 2 + 4 * count]))
                self._send(b"1")
            elif kind == b"B":
                bound = self._bind(prepared, body)
                self._send(b"2")
            elif kind == b"D" and body[:1] == b"S":
                sql, oids = prepared[body[1:-1]]
                self._send(b"t", struct.pack(f"!h{len(oids)}i", len(oids), *oids))
                self._describe(self.server.shape(sql))
            elif kind == b"D":
                self._describe(self.server.shape(bound[0]), bound[2])
            elif kind == b"E":
                sql, values, formats = bound
                self._data(self.server.run(sql, values), formats)
            elif kind == b"C":
                self._send(b"3")
            elif kind == b"S":
                self._send(b"Z", b"I")

    def _bind(self, prepared, body):
        _, name, rest = body.split(b"\0", 2)
        sql, oids = prepared[name]

        def shorts(at):
            count = struct.unpack_from("!h", rest, at)[0]
            return list(struct.unpack_from(f"!{count}h", rest, at + 2)), at + 2 + 2 * count

        formats, at = shorts(0)
        count, at = struct.unpack_from("!h", rest, at)[0], at + 2
        formats = formats * count if len(formats) == 1 else formats or [0] * count
        values = []
        for oid, code in zip(oids, formats, strict=True):
            size = struct.unpack_from("!i", rest, at)[0]
            values.append(_decode(oid, code == 1, rest[at + 4 : at + 4 + size]))
            at += 4 + size
        return sql, values, shorts(at)[0] or [0]

    def _describe(self, rows, formats=(0,)):
        body = struct.pack("!h", len(rows[0]))
        formats = list(formats) * len(rows[0]) if len(formats) == 1 else formats
        for number, (value, code) in enumerate(zip(rows[0], formats, strict=True)):
            body += f"c{number}".encode() + b"\0" + struct.pack("!ihihih", 0, 0, _oid(value), -1, -1, code)
        self._send(b"T", body)

    def _data(self, rows, formats):
        for row in rows:
            codes = formats * len(row) if len(formats) == 1 else formats
            cells = b"".join(_encode(value, code == 1) for value, code in zip(row, codes, strict=True))
            self._send(b"D", struct.pack("!h", len(row)) + cells)
        self._send(b"C", f"SELECT {len(rows)}\0".encode())


class _Redshift(socketserver.ThreadingTCPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), _Session)
        self.history = []
        self.lookups = []

    def shape(self, sql):
        if "pg_backend_pid" in sql:
            return [(SESSION_ID,)]
        if "sys_query_history" in sql:
            return [tuple(self._row(507, "", datetime.now()).values())]
        if "sys_external_query_detail" in sql:
            return [(507, 4096, 10, 2, 3, 1)]
        if "sys_query_detail" in sql:
            return [(507, 42)]
        return [(3,)]

    @staticmethod
    def _row(query_id, sql, started):
        values = {
            **dict.fromkeys(HISTORY_COLUMNS, 5000),
            "query_id": query_id,
            "elapsed_time": 1,
            "result_cache_hit": False,
            "status": "success   ",
            "query_text": sql.ljust(4000),
            "start_time": started,
        }
        return {column: values[column] for column in HISTORY_COLUMNS}

    def run(self, sql, values):
        if "sys_query_history" in sql:
            self.lookups.append((sql, values))
            session_id, since = values
            return [
                tuple(row.values()) for row in self.history if session_id == SESSION_ID and row["start_time"] >= since
            ]
        if "sys_" not in sql and "pg_backend_pid" not in sql:
            started = datetime.now(timezone.utc).replace(tzinfo=None)
            self.history.append(self._row(507 + len(self.history), sql, started))
        return self.shape(sql)


@pytest.fixture
def warehouse():
    with _Redshift() as server:
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        yield server
        server.shutdown()


@pytest.mark.parametrize("driver", ["redshift_connector", "psycopg"])
def test_external_query_is_matched_through_the_real_driver(monkeypatch, warehouse, driver):
    connector = pytest.importorskip("redshift_connector") if driver == "redshift_connector" else None
    monkeypatch.setattr(redshift, "redshift_connector", connector)
    monkeypatch.setattr(redshift, "psycopg", psycopg, raising=False)
    monkeypatch.setattr(redshift, "REDSHIFT_HISTORY_RETRY_DELAY_SECONDS", 0)
    adapter = redshift.RedshiftAdapter(
        host="127.0.0.1",
        port=warehouse.server_address[1],
        username="reader",
        password="unused",
        database="warehouse",
        ssl_enabled=False,
        sslmode="disable",
        table_mode="external",
        external_schema="lake",
    )
    connection = adapter._connect_with_driver(application_name="BenchBox", connect_timeout=5)
    try:
        assert type(connection).__module__.split(".")[0] == driver
        connection.autocommit = True
        result = adapter.execute_query(connection, QUERY, "Q13")
    finally:
        connection.close()

    assert result["status"] == "SUCCESS", result
    sent = warehouse.history[0]["query_text"].rstrip()
    assert sent == result["translated_query"]
    assert '"lake".orders' in sent
    assert "'%special%  requests%'" in sent and "'100%% sure'" in sent
    sql, (session_id, since) = warehouse.lookups[0]
    assert "session_id = $1 AND start_time >= $2" in sql
    assert session_id == SESSION_ID
    submitted = warehouse.history[0]["start_time"]
    assert timedelta() <= submitted - since - HISTORY_LOOKBACK < timedelta(seconds=30)
    timing = result["platform_timing"]
    assert timing["status"] == "valid", timing
    assert [request["id"] for request in timing["requests"]] == ["507"]
    fields = timing["requests"][0]["fields"]
    assert (fields["external_scan_bytes"], fields["read_rows"], timing["cache_hit"]) == (4096, 42, False)
