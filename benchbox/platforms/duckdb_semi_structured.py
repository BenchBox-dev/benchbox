from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from benchbox.utils.clock import elapsed_seconds, mono_time
from benchbox.utils.duckdb_paths import duckdb_path

if TYPE_CHECKING:
    from benchbox.core.semi_structured.benchmark import SemiStructuredBenchmark


def load_events(
    benchmark: SemiStructuredBenchmark, connection: Any, *, external: bool
) -> tuple[dict[str, int], float, None]:
    files = benchmark.verified_files()
    threads, version = connection.execute("SELECT current_setting('threads'), version()").fetchall()[0]
    start = mono_time()
    source = connection.read_parquet([duckdb_path(path) for path in files])
    if external:
        source.create_view("events", replace=False)
    else:
        source.insert_into("events")
    registration = elapsed_seconds(start)
    checkpoint = 0.0
    if not external:
        start = mono_time()
        connection.execute("CHECKPOINT")
        checkpoint = elapsed_seconds(start)
    relation = connection.table("events")
    column_type = str(relation.types[1])
    expected = benchmark.get_schema()["events"]["columns"][1]["type"]
    if relation.columns != ["event_id", "data"] or column_type != str(
        connection.sql(f"SELECT NULL::{expected}").types[0]
    ):
        raise ValueError(f"Expected events(event_id, data {expected}), got {relation.columns} {relation.types}")
    rows = relation.count("*").fetchall()[0][0]
    if rows != benchmark.spec.rows:
        raise ValueError(f"Loaded {rows} events; expected {benchmark.spec.rows}")
    evidence = benchmark.storage_evidence("external" if external else "native", threads)
    evidence.update(
        column_type=column_type,
        engine_version=version,
        setup_seconds=registration + checkpoint,
        checkpoint_seconds=checkpoint,
        cache_policy="post-load-count",
    )
    if external:
        evidence["registration_seconds"] = registration
    else:
        evidence["ingest_seconds"] = registration
        paths = connection.execute(
            "SELECT path FROM duckdb_databases() WHERE database_name = current_database()"
        ).fetchall()
        if paths and paths[0][0]:
            evidence["storage_bytes"] = Path(paths[0][0]).stat().st_size
        evidence["native_segments"] = connection.execute(
            "SELECT column_path, segment_type, compression, sum(count) FROM pragma_storage_info('events') "
            "WHERE column_name = 'data' GROUP BY ALL ORDER BY ALL"
        ).fetchall()
    benchmark.run_evidence = evidence
    return {"events": rows}, registration + checkpoint, None
