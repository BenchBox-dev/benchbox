from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

_INSERT_TIMEOUT_S = 7200


@dataclass(frozen=True)
class HttpEndpoint:
    host: str
    port: int
    database: str
    username: str
    password: str
    secure: bool = False


def _post_request(
    url: str, *, params: Mapping[str, str], data: Iterable[bytes] | bytes, auth: tuple[str, str], timeout: int
) -> Any:
    import requests

    return requests.post(url, params=params, data=data, auth=auth, timeout=timeout)


def _url(endpoint: HttpEndpoint) -> str:
    return f"{'https' if endpoint.secure else 'http'}://{endpoint.host}:{endpoint.port}/"


def http_select_arrow(endpoint: HttpEndpoint, query: str, settings: Mapping[str, object]) -> Any:
    import pyarrow as pa

    params = {"database": endpoint.database, **{key: str(value) for key, value in settings.items()}}
    response = _post_request(
        _url(endpoint),
        params=params,
        data=f"{query} FORMAT ArrowStream".encode(),
        auth=(endpoint.username, endpoint.password),
        timeout=_INSERT_TIMEOUT_S,
    )
    if response.status_code != 200:
        raise RuntimeError(f"ClickHouse HTTP query failed with {response.status_code}: {response.text[:500]}")
    return pa.ipc.open_stream(response.content).read_all()


def http_insert(
    endpoint: HttpEndpoint,
    table: str,
    insert_format: str,
    chunks: Iterable[bytes],
    settings: Mapping[str, object],
    columns: Sequence[str] | None = None,
    source: str = "",
) -> int:
    column_list = f" ({', '.join(columns)})" if columns else ""
    params = {
        "query": f"INSERT INTO {table}{column_list} {source}FORMAT {insert_format}",
        "database": endpoint.database,
        **{key: str(value) for key, value in settings.items()},
    }
    response = _post_request(
        _url(endpoint),
        params=params,
        data=chunks,
        auth=(endpoint.username, endpoint.password),
        timeout=_INSERT_TIMEOUT_S,
    )
    if response.status_code != 200:
        raise RuntimeError(
            f"ClickHouse HTTP insert into {table} failed with {response.status_code}: {response.text[:500]}"
        )
    summary = response.headers.get("X-ClickHouse-Summary")
    if summary is None:
        raise RuntimeError(f"ClickHouse HTTP insert into {table} returned no X-ClickHouse-Summary header")
    return int(json.loads(summary)["written_rows"])
