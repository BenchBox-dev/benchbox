from __future__ import annotations

import csv
import io
import re
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping

SUCCESS = "Success"
PUBLISH_TIMEOUT = "Publish Timeout"
LABEL_EXISTS = "Label Already Exists"
VISIBLE = "VISIBLE"
ABORTED = "ABORTED"
VISIBILITY_TIMEOUT_SECONDS = 600.0
_POLL_SECONDS = 2.0
_LABEL_PREFIX_LENGTH = 80


def new_label(table_name: str) -> str:
    prefix = re.sub(r"[^A-Za-z0-9_-]", "_", table_name)[:_LABEL_PREFIX_LENGTH]
    return f"benchbox_{prefix}_{uuid.uuid4().hex}"


def wait_until_visible(read_state: Callable[[], str], *, label: str) -> bool:
    deadline = time.monotonic() + VISIBILITY_TIMEOUT_SECONDS
    while True:
        state = read_state()
        if state == VISIBLE:
            return True
        if state == ABORTED:
            return False
        if time.monotonic() >= deadline:
            raise RuntimeError(
                f"Stream Load {label} is not visible after {VISIBILITY_TIMEOUT_SECONDS:.0f}s (last state: {state})"
            )
        time.sleep(_POLL_SECONDS)


def _lines(chunks: Iterable[bytes]) -> Iterator[bytes]:
    pending = b""
    for chunk in chunks:
        parts = (pending + chunk).split(b"\n")
        pending = parts.pop()
        for part in parts:
            yield part + b"\n"
    if pending:
        yield pending


def _single_character(value: str) -> str:
    return value if len(value) == 1 else value.encode().decode("unicode_escape")


def sent_row_count(chunks: Iterable[bytes], headers: Mapping[str, str], label: str) -> int:
    if headers.get("max_filter_ratio", "0") != "0":
        raise RuntimeError(
            f"Stream Load {label} is already visible, but the server keeps no row count for it and "
            "max_filter_ratio allows filtered rows"
        )
    if headers.get("format", "").lower() == "parquet":
        import pyarrow.parquet as pq

        return pq.ParquetFile(io.BytesIO(b"".join(chunks))).metadata.num_rows

    records: Iterable[object] = _lines(chunks)
    if "enclose" in headers:
        quote = headers["enclose"]
        escape = headers.get("escape")
        records = csv.reader(
            (line.decode("utf-8", "replace") for line in records),
            delimiter=_single_character(headers.get("column_separator", ",")),
            quotechar=quote,
            escapechar=escape if escape and escape != quote else None,
        )
    skipped = int(headers.get("skip_lines") or headers.get("skip_header") or 0)
    return sum(1 for _ in records) - skipped
