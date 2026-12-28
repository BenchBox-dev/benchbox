from __future__ import annotations

import logging
import os
import re
import socket
import threading
import uuid
from contextlib import contextmanager

import pytest

from .conftest import skip_unless_docker_service

pytestmark = [pytest.mark.integration, pytest.mark.docker_integration, pytest.mark.live_integration]

LOGGER = logging.getLogger(__name__)
PAYLOAD = b"1,a\n2,b\n3,c\n"


def _is_answered(received: bytes) -> bool:
    while received.startswith(b"HTTP/1.1 100"):
        received = received.partition(b"\r\n\r\n")[2]
    head, separator, body = received.partition(b"\r\n\r\n")
    length = re.search(rb"(?i)content-length: *(\d+)", head)
    return bool(separator and length) and len(body) >= int(length[1])


class _LosingProxy:
    def __init__(self, port: int) -> None:
        self.upstream = ("127.0.0.1", port)
        self.answers_to_lose = 1
        self.lost: list[bytes] = []
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                client, _ = self.listener.accept()
            except OSError:
                return
            server = socket.create_connection(self.upstream)
            lose = self.answers_to_lose > 0
            self.answers_to_lose -= lose
            threading.Thread(target=self._relay, args=(client, server), daemon=True).start()
            threading.Thread(target=self._relay, args=(server, client, lose), daemon=True).start()

    def _relay(self, source: socket.socket, sink: socket.socket, lose: bool = False) -> None:
        withheld = b""
        try:
            while data := source.recv(65536):
                if not lose:
                    sink.sendall(data)
                    continue
                withheld += data
                if _is_answered(withheld):
                    self.lost.append(withheld)
                    break
        except OSError:
            pass
        for side in (sink, source):
            try:
                side.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


@contextmanager
def losing_proxy(port: int):
    proxy = _LosingProxy(port)
    try:
        yield proxy
    finally:
        proxy.listener.close()


@contextmanager
def scratch_table(engine: str, port: int):
    import pymysql

    database = f"exactly_once_{uuid.uuid4().hex[:12]}"
    connection = pymysql.connect(host="127.0.0.1", port=port, user="root", password="", autocommit=True)

    def run(sql: str):
        with connection.cursor() as cursor:
            cursor.execute(sql)
            return cursor.fetchall()

    try:
        run(f"CREATE DATABASE {database}")
        run(
            f"CREATE TABLE {database}.t (id INT, v VARCHAR(8)) DUPLICATE KEY(id) "
            "DISTRIBUTED BY HASH(id) BUCKETS 1 PROPERTIES('replication_num'='1')"
        )
        yield database, lambda: run(f"SELECT COUNT(*) FROM {database}.t")[0][0]
    finally:
        run(f"DROP DATABASE IF EXISTS {database} FORCE")
        connection.close()


def _sql_port(engine: str, default: int) -> int:
    pytest.importorskip("pymysql")
    port = int(os.getenv(f"{engine.upper()}_HOST_PORT", str(default)))
    if not os.environ.get(f"BENCHBOX_REQUIRE_{engine.upper()}"):
        skip_unless_docker_service("localhost", port, platform=engine)
    return port


@pytest.mark.live_starrocks
def test_starrocks_loads_once_when_the_answer_is_lost() -> None:
    import requests

    from benchbox.platforms.starrocks.stream_load import StreamLoadTarget, stream_load

    port = _sql_port("starrocks", 19030)
    http_port = int(os.getenv("STARROCKS_HTTP_PORT", "18040"))
    headers = {"format": "CSV", "column_separator": ",", "label": f"once_{uuid.uuid4().hex}"}

    with scratch_table("starrocks", port) as (database, count), losing_proxy(http_port) as proxy:
        target = StreamLoadTarget("127.0.0.1", proxy.port, database, "root", "", port)

        assert stream_load(target, "t", headers, lambda: iter([PAYLOAD]), LOGGER) == 3
        assert len(proxy.lost) == 1
        assert count() == 3

        answer = requests.put(
            f"http://127.0.0.1:{http_port}/api/{database}/t/_stream_load",
            headers={**headers, "Expect": "100-continue"},
            data=PAYLOAD,
            auth=("root", ""),
            timeout=60,
        ).json()
        assert answer["Status"] == "Label Already Exists"
        assert count() == 3


@pytest.mark.live_doris
def test_doris_loads_once_when_the_answer_is_lost() -> None:
    from benchbox.platforms.doris import DorisAdapter

    port = _sql_port("doris", 19031)
    http_port = int(os.getenv("DORIS_HTTP_PORT", "18030"))
    be_http_port = int(os.getenv("DORIS_BE_HTTP_PORT", "18040"))

    with scratch_table("doris", port) as (database, count), losing_proxy(be_http_port) as proxy:
        adapter = DorisAdapter(
            host="127.0.0.1", port=port, http_port=http_port, be_http_port=proxy.port, database=database
        )
        url = f"http://127.0.0.1:{http_port}/api/{database}/t/_stream_load"
        headers = adapter._stream_load_headers(format_name="csv", delimiter=",")
        headers["label"] = f"once_{uuid.uuid4().hex}"

        for _ in ("lost answer", "label already exists"):
            response = adapter._stream_load_put(url, PAYLOAD, headers)
            assert adapter._handle_stream_load_response(response, context="exactly once")["NumberLoadedRows"] == 3
            assert count() == 3
        assert len(proxy.lost) == 1
