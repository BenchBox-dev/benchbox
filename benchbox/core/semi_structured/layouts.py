from __future__ import annotations

import hashlib
import json
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any, cast

from benchbox.core.semi_structured.answers import answers
from benchbox.core.semi_structured.events import Event, EventSpec, events
from benchbox.utils.duckdb_paths import duckdb_path

if TYPE_CHECKING:
    from collections.abc import Iterator

    from duckdb import DuckDBPyConnection

RECEIPT_NAME = "semi_structured_manifest.json"
_STRUCT_TYPE = (
    "STRUCT(event_id BIGINT, kind VARCHAR, user_id BIGINT, time_us BIGINT, region VARCHAR, bucket BIGINT, "
    "payload STRUCT(mirror BIGINT, cid VARCHAR, nested {nested}, items STRUCT(qty BIGINT)[], "
    "amount VARCHAR, text VARCHAR, coupon VARCHAR, revision BIGINT, "
    "request STRUCT(cache STRUCT(hits BIGINT), probe STRUCT(path VARCHAR)), "
    "batch STRUCT(ingest STRUCT(bytes BIGINT), mutation STRUCT(operation VARCHAR)), "
    "device STRUCT(reading STRUCT(value BIGINT, unit VARCHAR), tag VARCHAR), "
    "page STRUCT(engagement STRUCT(duration_ms BIGINT), params MAP(VARCHAR, VARCHAR)), "
    "schema STRUCT(revision STRUCT(version BIGINT), fields STRUCT(name VARCHAR, type VARCHAR)[]), "
    "model STRUCT(usage STRUCT(tokens BIGINT), tools STRUCT(name VARCHAR, arguments VARCHAR[])[])), "
    "attributes MAP(VARCHAR, BIGINT))"
)

_ENVELOPE = {"kind": "VARCHAR", "user_id": "BIGINT", "time_us": "BIGINT", "region": "VARCHAR", "bucket": "BIGINT"}
_TYPED_FIELDS = {**_ENVELOPE, "payload.text": "VARCHAR", "payload.nested.code": "BIGINT"}
_ENVELOPE_DDL = ", ".join(f"{name} {typ}" for name, typ in _ENVELOPE.items())
_SHREDDING = {
    "unshredded": "VARIANT",
    "envelope": f"STRUCT({_ENVELOPE_DDL})",
    "deep": f"STRUCT({_ENVELOPE_DDL}, payload STRUCT(text VARCHAR, nested STRUCT(code BIGINT)))",
}
_CODECS = frozenset({"zstd", "snappy", "uncompressed"})
_LAYOUTS = frozenset({*_SHREDDING, "mixed", "json", "struct"})


def schema_type(layout: str, depth: int = 4) -> str:
    if layout not in _LAYOUTS:
        raise ValueError(f"Unknown semi-structured layout: {layout!r}")
    if layout == "struct":
        nested = "STRUCT(code BIGINT, next " * (depth - 1) + "STRUCT(code BIGINT)" + ")" * (depth - 1)
        return _STRUCT_TYPE.format(nested=nested)
    return "VARCHAR" if layout == "json" else "VARIANT"


def copy_options(layout: str, codec: str, row_group_size: int) -> str:
    schema_type(layout)
    if layout == "mixed":
        raise ValueError("COPY requires a single physical layout, not mixed")
    if codec not in _CODECS:
        raise ValueError(f"Unsupported semi-structured codec: {codec!r}")
    if type(row_group_size) is not int or row_group_size < 2048:
        raise ValueError("Semi-structured row_group_size must be an integer >= 2048")
    options = f"FORMAT PARQUET, COMPRESSION {codec}, ROW_GROUP_SIZE {row_group_size}"
    if layout in _SHREDDING:
        options += f", SHREDDING {{'data': '{_SHREDDING[layout]}'}}"
    return options


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def event_line(event: Event) -> str:
    return f'{{"event_id":{event["event_id"]},"data":{_json(event)}}}\n'


def _physical_leaves(connection: DuckDBPyConnection, path: Path) -> dict[tuple[str, ...], str]:
    schema = iter(
        connection.execute(
            "SELECT name, num_children, duckdb_type FROM parquet_schema(?)", [duckdb_path(path)]
        ).fetchall()
    )

    def walk(parent: tuple[str, ...], children: int) -> Iterator[tuple[tuple[str, ...], str]]:
        for _ in range(children):
            name, count, logical_type = next(schema)
            child = (*parent, name)
            if count:
                yield from walk(child, count)
            else:
                yield child, logical_type

    _, root_children, _ = next(schema)
    return dict(walk((), root_children))


def inspect_file(connection: DuckDBPyConnection, path: Path, layout: str, codec: str, depth: int = 4) -> dict[str, Any]:
    path_arg = [duckdb_path(path)]
    footers = connection.execute("SELECT num_rows, num_row_groups FROM parquet_file_metadata(?)", path_arg).fetchall()
    if not footers:
        raise ValueError(f"Missing Parquet footer: {path.name}")
    footer = footers[0]
    rows, groups = footer
    expected = _ENVELOPE if layout == "envelope" else _TYPED_FIELDS if layout == "deep" else {}
    if layout in _SHREDDING:
        paths = _physical_leaves(connection, path)
        expected_paths = {
            ("data", *(part for key_part in key.split(".") for part in ("typed_value", key_part)), "typed_value"): typ
            for key, typ in expected.items()
        }
        typed = {name: typ for name, typ in paths.items() if name[-1] == "typed_value"}
        if typed != expected_paths or not {("data", "metadata"), ("data", "value")} <= paths.keys():
            raise ValueError(f"Parquet shredding does not match {layout!r}: {path.name}")
    codecs = connection.execute("SELECT DISTINCT compression FROM parquet_metadata(?)", path_arg).fetchall()
    if any(compression != codec.upper() for (compression,) in codecs):
        raise ValueError(f"Parquet compression does not match {codec!r}: {path.name}")
    columns = connection.execute("DESCRIBE SELECT * FROM read_parquet(?, hive_partitioning=false)", path_arg).fetchall()
    (declared_type,) = connection.execute(f"SELECT typeof(NULL::{schema_type(layout, depth)})").fetchall()[0]
    if [(col[0], col[1]) for col in columns] != [("event_id", "BIGINT"), ("data", declared_type)]:
        raise ValueError(f"Parquet schema does not match {layout!r}: {path.name}")
    return {"rows": rows, "row_groups": groups, "promoted_paths": sorted(expected)}


def _members(layout: str, rows: int) -> list[tuple[str, str, int, int]]:
    if layout != "mixed":
        return [("events.parquet", layout, 0, rows)]
    if rows < 2:
        raise ValueError("Mixed layout requires at least two events")
    split = rows // 2
    return [("events-0.parquet", "unshredded", 0, split), ("events-1.parquet", "deep", split, rows)]


def _identity(
    spec: EventSpec, layout: str, codec: str, row_group_size: int, clustered: bool, writer: str
) -> dict[str, Any]:
    if writer.startswith("1.") and layout in {"unshredded", "mixed"}:
        raise ValueError(f"DuckDB {writer} cannot disable automatic shredding; use DuckDB 2.x or an explicit layout")
    if type(clustered) is not bool:
        raise ValueError("Semi-structured clustered must be a boolean")
    for _, member, _, _ in _members(layout, spec.rows):
        copy_options(member, codec, row_group_size)
    return {
        "version": 1,
        "spec": asdict(spec),
        "layout": layout,
        "writer": writer,
        "codec": codec,
        "row_group_size": row_group_size,
        "clustered": clustered,
        "schema_type": schema_type(layout, spec.depth),
    }


def _file_evidence(
    connection: DuckDBPyConnection, directory: Path, spec: EventSpec, layout: str, codec: str
) -> dict[str, Any]:
    files, file_rows, hashes, promoted_paths = [], [], [], []
    row_groups = total_bytes = 0
    for name, member, start, stop in _members(layout, spec.rows):
        path = directory / name
        proof = inspect_file(connection, path, member, codec, spec.depth)
        if proof["rows"] != stop - start:
            raise ValueError(f"Unexpected row count for {name}: {proof['rows']}")
        files.append(name)
        file_rows.append(proof["rows"])
        promoted_paths.append(proof["promoted_paths"])
        row_groups += proof["row_groups"]
        total_bytes += path.stat().st_size
        with path.open("rb") as stream:
            hashes.append(hashlib.file_digest(stream, "sha256").hexdigest())
    return {
        "files": files,
        "file_rows": file_rows,
        "sha256": hashes,
        "promoted_paths": promoted_paths,
        "row_groups": row_groups,
        "bytes": total_bytes,
    }


def generate(
    directory: Path,
    spec: EventSpec,
    layout: str,
    codec: str = "zstd",
    row_group_size: int = 65536,
    clustered: bool = False,
    *,
    force: bool = False,
) -> dict[str, Any]:
    import duckdb

    identity = _identity(spec, layout, codec, row_group_size, clustered, duckdb.__version__)
    members = _members(layout, spec.rows)
    if not force:
        if (directory / RECEIPT_NAME).exists():
            return verify(directory, spec, layout, codec, row_group_size, clustered)
        for name, _, _, _ in members:
            if (directory / name).exists():
                raise ValueError(f"Cannot overwrite semi-structured file without a receipt: {name}")
    directory.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=directory, prefix=".semi-structured-") as tmp, duckdb.connect() as connection:
        staging = Path(tmp)
        source = staging / "source.ndjson"
        logical_hash = hashlib.sha256()

        def records() -> Iterator[dict[str, Any]]:
            with source.open("wb") as stream:
                for event in events(spec):
                    line = event_line(event).encode()
                    stream.write(line)
                    logical_hash.update(line)
                    yield cast(dict[str, Any], event)

        expected_answers = answers(records(), spec.profile)
        data_type = identity["schema_type"]
        data_expression = f"data::VARIANT::{data_type}" if layout == "struct" else f"data::{data_type}"
        order = "CAST(data->>'bucket' AS BIGINT), event_id" if clustered else "hash(event_id), event_id"
        for name, member, start, stop in members:
            options = copy_options(member, codec, row_group_size)
            connection.execute(
                f"""COPY (
                    SELECT event_id, {data_expression} AS data
                    FROM read_ndjson($1, columns = {{'event_id':'BIGINT','data':'JSON'}})
                    WHERE event_id >= $2 AND event_id < $3 ORDER BY {order}
                ) TO $4 ({options})""",
                [duckdb_path(source), start, stop, str(staging / name)],
            )
        receipt = {
            **identity,
            **_file_evidence(connection, staging, spec, layout, codec),
            "logical_sha256": logical_hash.hexdigest(),
            "answers": expected_answers,
        }
        receipt["receipt_sha256"] = hashlib.sha256(_json(receipt).encode()).hexdigest()
        encoded = _json(receipt)
        (staging / RECEIPT_NAME).write_text(encoded + "\n", encoding="utf-8")
        for name, _, _, _ in members:
            (staging / name).replace(directory / name)
        (staging / RECEIPT_NAME).replace(directory / RECEIPT_NAME)
    return json.loads(encoded)


def verify(
    directory: Path, spec: EventSpec, layout: str, codec: str, row_group_size: int, clustered: bool
) -> dict[str, Any]:
    import duckdb

    identity = _identity(spec, layout, codec, row_group_size, clustered, duckdb.__version__)
    try:
        receipt = json.loads((directory / RECEIPT_NAME).read_text(encoding="utf-8"))
        if not isinstance(receipt, dict) or any(receipt.get(key) != value for key, value in identity.items()):
            raise ValueError("Semi-structured receipt identity mismatch")
        receipt_hash = receipt.pop("receipt_sha256", None)
        if receipt_hash != hashlib.sha256(_json(receipt).encode()).hexdigest():
            raise ValueError("Semi-structured receipt checksum mismatch")
        receipt["receipt_sha256"] = receipt_hash
        with duckdb.connect() as connection:
            evidence = _file_evidence(connection, directory, spec, layout, codec)
    except (OSError, duckdb.Error) as error:
        raise ValueError(f"Cannot verify semi-structured dataset: {error}") from error
    if any(receipt.get(key) != value for key, value in evidence.items()):
        raise ValueError("Semi-structured Parquet file evidence mismatch")
    digest = receipt.get("logical_sha256")
    if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        raise ValueError("Invalid semi-structured logical hash")
    if not isinstance(receipt.get("answers"), dict):
        raise ValueError("Missing semi-structured query answers")
    return receipt
