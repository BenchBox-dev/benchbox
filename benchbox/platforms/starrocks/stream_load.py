from __future__ import annotations

import base64
import json
import re
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from benchbox.platforms.base.data_loading import (
    FileFormatHandler,
    FileFormatRegistry,
    _open_binary_stream,
    validate_sql_identifier,
)
from benchbox.platforms.starrocks import _dependencies
from benchbox.platforms.stream_load_labels import (
    ABORTED,
    LABEL_EXISTS,
    PUBLISH_TIMEOUT,
    SUCCESS,
    VISIBLE,
    new_label,
    sent_row_count,
    wait_until_visible,
)

_CHUNK_BYTES = 8 * 1024 * 1024
_NULL_MARKER = "\\N"
_NULL_TEXT_TOKENS = ("nan", "inf", "-inf", "+inf")
_PARQUET_NULL_SENTINEL = "\x00benchbox-null\x00"
_QUOTED_PARQUET_NULL = re.compile(rb'(?<![^,\n])"\x00benchbox-null\x00"(?=[,\n]|\Z)')
_MAX_ATTEMPTS = 3
_UNKNOWN_STATE = "UNKNOWN"


def treats_empty_as_null(delimiter: str, null_marker: str | None = None) -> bool:
    return delimiter == "," or null_marker == ""


def null_mapped_columns_header(columns: list[str], *, text_tokens: bool) -> str:
    tokens = ("", *_NULL_TEXT_TOKENS) if text_tokens else ("",)
    token_list = ",".join(f"'{token}'" for token in tokens)
    sources = [f"tmp_{index}" for index in range(len(columns))]
    mappings = [
        f"`{column}`=if(lower({source}) in ({token_list}),NULL,{source})"
        for column, source in zip(columns, sources, strict=True)
    ]
    return ",".join(sources + mappings)


def file_chunks(file_path: Path) -> Iterator[bytes]:
    handler = FileFormatRegistry.get_compression_handler(file_path)
    with _open_binary_stream(file_path, handler) as source:
        pending_cr = b""
        while chunk := source.read(_CHUNK_BYTES):
            data = pending_cr + chunk
            pending_cr = b"\r" if data.endswith(b"\r") else b""
            data = data[: len(data) - len(pending_cr)].replace(b"\r\n", b"\n")
            if data:
                yield data
        if pending_cr:
            yield pending_cr


def parquet_csv_chunks(file_path: Path, batch_rows: int = 65_536) -> Iterator[bytes]:
    import pyarrow as pa
    import pyarrow.compute as pc
    import pyarrow.csv as pacsv
    import pyarrow.parquet as pq

    options = pacsv.WriteOptions(include_header=False, quoting_style="needed")
    for batch in pq.ParquetFile(file_path).iter_batches(batch_size=batch_rows):
        columns = [
            pc.fill_null(column, _PARQUET_NULL_SENTINEL)
            if pa.types.is_string(column.type) or pa.types.is_large_string(column.type)
            else column
            for column in batch.columns
        ]
        sink = pa.BufferOutputStream()
        pacsv.write_csv(pa.Table.from_arrays(columns, names=batch.schema.names), sink, options)
        marker = _NULL_MARKER.encode()
        yield _QUOTED_PARQUET_NULL.sub(lambda _: marker, sink.getvalue().to_pybytes())


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


def _authorization(username: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode()


@dataclass(frozen=True)
class StreamLoadTarget:
    host: str
    http_port: int
    database: str
    username: str
    password: str
    sql_port: int = 9030


def stream_load(
    target: StreamLoadTarget,
    table_name: str,
    headers: dict[str, str],
    chunks: Callable[[], Iterator[bytes]],
    logger: Any,
) -> int:
    requests = _dependencies.requests
    if requests is None:
        raise ImportError("StarRocks Stream Load requires the 'requests' package")

    url = f"http://{target.host}:{target.http_port}/api/{target.database}/{table_name}/_stream_load"
    request_headers = {
        "Authorization": _authorization(target.username, target.password),
        "Expect": "100-continue",
        "max_filter_ratio": "0",
        "strict_mode": "false",
        **headers,
    }
    label = request_headers.setdefault("label", new_label(table_name))

    attempt = 1
    while True:
        delay = 5 * attempt
        try:
            response = requests.put(url, headers=request_headers, data=chunks(), timeout=7200)
        except (requests.ConnectionError, requests.Timeout) as exc:
            failure = f"STREAM LOAD connection error for {table_name}: {exc}"
        else:
            if response.status_code in (200, 307):
                if attempt < _MAX_ATTEMPTS and _backend_unavailable(response):
                    logger.warning(
                        "STREAM LOAD BE unavailable for %s (attempt %d/%d); retrying",
                        table_name,
                        attempt,
                        _MAX_ATTEMPTS,
                    )
                    _sleep(10 * attempt)
                    attempt += 1
                    continue
                result = json.loads(response.text)
                if result.get("Status") != LABEL_EXISTS:
                    return _loaded_rows(target, table_name, result, logger)
                failure = f"STREAM LOAD for {table_name}: label {label} exists but no record shows its load visible"
            elif 500 <= response.status_code < 600:
                failure = f"STREAM LOAD HTTP {response.status_code} for {table_name}: {response.text[:500]}"
            else:
                raise RuntimeError(f"STREAM LOAD HTTP {response.status_code} for {table_name}: {response.text[:500]}")

        rows = _earlier_load_rows(target, label, logger)
        if rows is not None:
            return rows if rows >= 0 else sent_row_count(chunks(), request_headers, label)
        if attempt >= _MAX_ATTEMPTS:
            raise RuntimeError(failure)
        logger.warning("%s (attempt %d/%d); retrying", failure, attempt, _MAX_ATTEMPTS)
        _sleep(delay)
        attempt += 1


def _loaded_rows(target: StreamLoadTarget, table_name: str, result: dict[str, Any], logger: Any) -> int:
    status = result.get("Status")
    if status == PUBLISH_TIMEOUT:
        label, txn_id = result["Label"], int(result["TxnId"])
        if not wait_until_visible(lambda: _transaction_state(target, txn_id, logger), label=label):
            raise RuntimeError(f"STREAM LOAD for {table_name}: transaction {txn_id} was aborted after Publish Timeout")
    elif status != SUCCESS:
        raise RuntimeError(f"STREAM LOAD failed for {table_name}: {result.get('Message', result)}")
    return int(result.get("NumberLoadedRows", 0))


def _query(target: StreamLoadTarget, sql: str, parameters: tuple[Any, ...], logger: Any) -> list[dict[str, Any]] | None:
    pymysql = _dependencies.pymysql
    if pymysql is None:
        raise ImportError("Confirming a StarRocks Stream Load requires the 'pymysql' package")
    try:
        connection = pymysql.connect(
            host=target.host,
            port=target.sql_port,
            user=target.username,
            password=target.password,
            connect_timeout=30,
            read_timeout=30,
            write_timeout=30,
            autocommit=True,
        )
        try:
            cursor = connection.cursor()
            try:
                cursor.execute(sql, parameters)
                names = [column[0] for column in cursor.description]
                return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]
            finally:
                cursor.close()
        finally:
            connection.close()
    except (pymysql.Error, OSError) as exc:
        logger.warning("Could not read StarRocks load state: %s", exc)
        return None


def _transaction_state(target: StreamLoadTarget, txn_id: int, logger: Any) -> str:
    database = validate_sql_identifier(target.database, "database name")
    records = _query(target, f"SHOW TRANSACTION FROM `{database}` WHERE id = %s", (txn_id,), logger)
    return records[0]["TransactionStatus"] if records else _UNKNOWN_STATE


def _earlier_load_rows(target: StreamLoadTarget, label: str, logger: Any) -> int | None:
    loaded: list[int] = []

    def read_state() -> str:
        records = _query(
            target,
            "SELECT STATE, SINK_ROWS FROM information_schema.loads WHERE DB_NAME = %s AND LABEL = %s",
            (target.database, label),
            logger,
        )
        if records is None:
            return _UNKNOWN_STATE
        for record in records:
            if record["STATE"] == "FINISHED":
                loaded.append(int(record["SINK_ROWS"]))
                return VISIBLE
        pending = [record["STATE"] for record in records if record["STATE"] != "CANCELLED"]
        return pending[0] if pending else ABORTED

    return loaded[0] if wait_until_visible(read_state, label=label) else None


def _backend_unavailable(response: Any) -> bool:
    try:
        return ":0" in json.loads(response.text).get("Message", "")
    except ValueError:
        return False


def _table_columns(connection: Any, table_name: str) -> list[str]:
    cursor = connection.cursor()
    try:
        cursor.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = DATABASE() AND table_name = %s ORDER BY ordinal_position",
            (table_name,),
        )
        return [row[0] for row in cursor.fetchall()]
    finally:
        cursor.close()


class StarRocksStreamLoadHandler(FileFormatHandler):
    def __init__(
        self,
        delimiter: str,
        target: StreamLoadTarget,
        *,
        null_empty_strings: bool = True,
        has_header: bool = False,
    ) -> None:
        self.delimiter = delimiter
        self.target = target
        self.null_empty_strings = null_empty_strings
        self.has_header = has_header

    def get_delimiter(self) -> str:
        return self.delimiter

    def load_table(self, table_name: str, file_path: Path, connection: Any, benchmark: Any, logger: Any) -> int:
        validate_sql_identifier(table_name, "table name")
        headers = {"column_separator": self.delimiter, "format": "CSV", "enclose": '"'}
        if self.has_header:
            headers["skip_header"] = "1"
        if self.null_empty_strings:
            columns = _table_columns(connection, table_name)
            headers["columns"] = null_mapped_columns_header(columns, text_tokens=self.delimiter == ",")
        return stream_load(self.target, table_name, headers, lambda: file_chunks(file_path), logger)


class StarRocksParquetHandler(FileFormatHandler):
    def __init__(self, target: StreamLoadTarget) -> None:
        self.target = target

    def get_delimiter(self) -> str:
        return ""

    def load_table(self, table_name: str, file_path: Path, connection: Any, benchmark: Any, logger: Any) -> int:
        validate_sql_identifier(table_name, "table name")
        import pyarrow.parquet as pq

        parquet_file = pq.ParquetFile(file_path)
        if parquet_file.metadata.num_rows == 0:
            return 0
        names = [validate_sql_identifier(name, "column name") for name in parquet_file.schema_arrow.names]
        headers = {
            "column_separator": ",",
            "format": "CSV",
            "enclose": '"',
            "columns": ",".join(f"`{name}`" for name in names),
        }
        return stream_load(self.target, table_name, headers, lambda: parquet_csv_chunks(file_path), logger)
