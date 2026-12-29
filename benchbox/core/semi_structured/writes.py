from __future__ import annotations

import json
from collections.abc import Iterable, Iterator
from dataclasses import replace
from itertools import chain, islice, zip_longest
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any

from benchbox.utils.clock import elapsed_seconds, mono_time
from benchbox.utils.duckdb_paths import duckdb_path

from .events import Event, EventSpec, events
from .layouts import copy_options, event_line, inspect_file

if TYPE_CHECKING:
    from duckdb import DuckDBPyConnection

_NDJSON = (
    "SELECT event_id, CAST(data AS VARIANT) AS data FROM read_ndjson(?, columns={'event_id':'BIGINT','data':'JSON'})"
)
_PARQUET = "SELECT event_id, data FROM read_parquet(?, hive_partitioning=false)"
_NATIVE = "SELECT event_id, data FROM events"
_UPDATE = """
UPDATE events SET data = CAST(json_merge_patch(to_json(data),
    json_object('payload', json_object('nested', json_object('code', ?)))) AS VARIANT)
WHERE event_id = ?
"""


def _write_ndjson(path: Path, source: Iterable[Event]) -> int:
    with path.open("w", encoding="utf-8", newline="\n") as output:
        output.writelines(map(event_line, source))
    return path.stat().st_size


def _late_events(spec: EventSpec, count: int) -> Iterator[Event]:
    late_spec = replace(spec, rows=2 * count, profile="write", drift=1.0, evolution=True)
    for event_id, event in enumerate(islice(events(late_spec), count, None), spec.rows):
        event["event_id"] = event_id
        yield event


def _updated_events(spec: EventSpec, event_id: int, code: int) -> Iterator[Event]:
    for event in events(spec):
        if event["event_id"] == event_id:
            event["payload"]["nested"]["code"] = code
        yield event


def _verify_rows(
    connection: DuckDBPyConnection, relation: str, parameters: list[Any], expected: Iterable[Event]
) -> None:
    cursor = connection.execute(f"SELECT event_id, to_json(data) FROM ({relation}) ORDER BY event_id", parameters)
    rows = chain.from_iterable(iter(lambda: cursor.fetchmany(1024), []))
    for actual, event in zip_longest(rows, expected):
        if actual is None or event is None or actual[0] != event["event_id"] or json.loads(actual[1]) != event:
            raise ValueError(f"Write read-back differs at event_id {None if event is None else event['event_id']}")


def _measure(
    connection: DuckDBPyConnection, statement: str, parameters: list[Any], *, checkpoint: bool = False
) -> float:
    start = mono_time()
    connection.execute(statement, parameters).fetchall()
    if checkpoint:
        connection.execute("CHECKPOINT")
    return elapsed_seconds(start)


def _buffer_memory(connection: DuckDBPyConnection) -> int | None:
    available = connection.execute("SELECT 1 FROM duckdb_functions() WHERE function_name = 'duckdb_memory'").fetchall()
    if not available:
        return None
    return connection.execute("SELECT sum(memory_usage_bytes) FROM duckdb_memory()").fetchall()[0][0]


def _metrics(
    duration: float,
    rows: int,
    input_bytes: int,
    output_bytes: int,
    logical_bytes: int,
    physical_layout: dict[str, Any],
    durability: str,
    memory: int | None,
) -> dict[str, Any]:
    return {
        "duration_seconds": duration,
        "rows": rows,
        "rows_per_second": rows / duration if duration else None,
        "input_bytes": input_bytes,
        "logical_bytes": logical_bytes,
        "output_bytes": output_bytes,
        "compression_ratio": logical_bytes / output_bytes,
        "write_amplification": output_bytes / input_bytes,
        "write_amplification_basis": "output_file_bytes_per_input_byte",
        "durability": durability,
        "physical_layout": physical_layout,
        "post_write_buffer_memory_bytes": memory,
    }


def _connect(path: Path, *, read_only: bool = False) -> DuckDBPyConnection:
    import duckdb

    config = {} if read_only else {"storage_compatibility_version": "latest"}
    return duckdb.connect(str(path), read_only=read_only, config=config)


def _native_layout(path: Path, expected: Iterable[Event], rows: int) -> dict[str, Any]:
    with _connect(path, read_only=True) as connection:
        columns = connection.execute("DESCRIBE events").fetchall()
        if [(column[0], column[1]) for column in columns] != [("event_id", "BIGINT"), ("data", "VARIANT")]:
            raise ValueError("Native write did not produce events(event_id BIGINT, data VARIANT)")
        _verify_rows(connection, _NATIVE, [], expected)
    return {"layout": "native", "data_type": "VARIANT", "rows": rows}


def run_writes(
    directory: Path, spec: EventSpec, codec: str = "zstd", row_group_size: int = 65536
) -> dict[str, dict[str, Any]]:
    if spec.rows == 0:
        raise ValueError("The write workload requires at least one event")
    import duckdb

    if duckdb.__version__.startswith("1."):
        raise ValueError("The write suite needs DuckDB 2.x to verify unshredded output")
    options = {layout: copy_options(layout, codec, row_group_size) for layout in ("unshredded", "envelope", "deep")}
    results: dict[str, dict[str, Any]] = {}
    directory.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="semi-structured-writes-", dir=directory) as temporary:
        root = Path(temporary)
        ndjson, native, checkpoint, updated = (
            root / name for name in ("events.ndjson", "native.db", "checkpoint.db", "updated.db")
        )
        logical_bytes = _write_ndjson(ndjson, events(spec))
        with _connect(native) as connection:
            elapsed = _measure(connection, f"CREATE TABLE events AS {_NDJSON}", [duckdb_path(ndjson)], checkpoint=True)
            memory = _buffer_memory(connection)
        results["ndjson_to_native"] = _metrics(
            elapsed,
            spec.rows,
            logical_bytes,
            native.stat().st_size,
            logical_bytes,
            _native_layout(native, events(spec), spec.rows),
            "checkpoint_reopened",
            memory,
        )

        with _connect(native, read_only=True) as connection:

            def write_parquet(
                name: str,
                layout: str,
                relation: str,
                parameters: list[Any],
                input_bytes: int,
                *,
                late_count: int = 0,
                baseline: Path | None = None,
            ) -> Path:
                path = root / f"{name}.parquet"
                elapsed = _measure(connection, f"COPY ({relation}) TO ? ({options[layout]})", [*parameters, str(path)])
                memory = _buffer_memory(connection)
                evidence = {"layout": layout, **inspect_file(connection, path, layout, codec)}
                rows = late_count or spec.rows
                if baseline is None:
                    _verify_rows(connection, _PARQUET, [duckdb_path(path)], events(spec))
                    baseline_bytes = logical_bytes
                else:
                    members = [duckdb_path(baseline), duckdb_path(path)]
                    _verify_rows(connection, _PARQUET, [members], chain(events(spec), _late_events(spec, late_count)))
                    evidence = {
                        "layout": "mixed",
                        "rows": spec.rows + late_count,
                        "members": [results["native_to_shredded"]["physical_layout"], evidence],
                    }
                    baseline_bytes = input_bytes
                results[name] = _metrics(
                    elapsed,
                    rows,
                    input_bytes,
                    path.stat().st_size,
                    baseline_bytes,
                    evidence,
                    "parquet_reopened",
                    memory,
                )
                return path

            native_bytes = native.stat().st_size
            write_parquet("native_to_unshredded", "unshredded", _NATIVE, [], native_bytes)
            envelope = write_parquet("native_to_shredded", "envelope", _NATIVE, [], native_bytes)
            envelope_bytes = envelope.stat().st_size
            write_parquet("shredded_to_shredded", "envelope", _PARQUET, [duckdb_path(envelope)], envelope_bytes)
            write_parquet("new_shredding_layout_rewrite", "deep", _PARQUET, [duckdb_path(envelope)], envelope_bytes)
            late_count = max(1, spec.rows // 4)
            late_path = root / "late.ndjson"
            late_bytes = _write_ndjson(late_path, _late_events(spec, late_count))
            write_parquet(
                "heterogeneous_append",
                "deep",
                _NDJSON,
                [duckdb_path(late_path)],
                late_bytes,
                late_count=late_count,
                baseline=envelope,
            )

        with _connect(checkpoint) as connection:
            elapsed = _measure(
                connection, f"CREATE TABLE events AS {_PARQUET}", [duckdb_path(envelope)], checkpoint=True
            )
            memory = _buffer_memory(connection)
        results["parquet_to_native_checkpoint"] = _metrics(
            elapsed,
            spec.rows,
            envelope_bytes,
            checkpoint.stat().st_size,
            logical_bytes,
            _native_layout(checkpoint, events(spec), spec.rows),
            "checkpoint_reopened",
            memory,
        )

        copyfile(checkpoint, updated)
        target = next(islice(events(spec), min(1, spec.rows - 1), None))
        event_id, new_code = target["event_id"], target["payload"]["nested"]["code"] + 1
        mutation_bytes = len(event_line(target).encode("utf-8"))
        with _connect(updated) as connection:
            elapsed = _measure(connection, _UPDATE, [new_code, event_id], checkpoint=True)
            memory = _buffer_memory(connection)
        results["nested_update"] = _metrics(
            elapsed,
            1,
            mutation_bytes,
            updated.stat().st_size,
            logical_bytes,
            _native_layout(updated, _updated_events(spec, event_id, new_code), spec.rows),
            "checkpoint_reopened",
            memory,
        )
    return results
