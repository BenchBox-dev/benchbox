#!/usr/bin/env python3
from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path.cwd()))

from benchbox.core.tpcdi.platform_profile import profile_for
from tests.integration.core import test_tpcdi_concurrent_reader_visibility as visibility

TABLE = "swap_probe"
ROWS = 1000
READS = 80_000
READERS = 4


def engine(name: str) -> tuple[Any, Any]:
    if name == "ducklake":
        return visibility.ducklake_engine(Path(tempfile.mkdtemp()))
    if name == "clickhouse-server":
        return visibility.clickhouse_server_engine(name)
    return getattr(visibility, f"{name}_engine")()


def reader_query(name: str, hooks: Any, connection: Any) -> Any:
    sql = f"SELECT count(*) FROM {TABLE}"
    if name == "clickhouse-server":
        raw = hooks._adapter.new_stream_connection(connection, benchmark_type="tpcdi")
        return lambda: tuple(raw.execute(sql).fetchone())
    session = hooks.visibility_session(connection)
    execute = getattr(session, "execute", None)
    return lambda: tuple(execute(sql).fetchone())


def main(name: str, report: str) -> int:
    hooks, connection = engine(name)
    writer = hooks.writer_session(connection)
    create = f"CREATE TABLE {TABLE} AS SELECT * FROM range({ROWS})"
    if name == "clickhouse-server":
        create = f"CREATE TABLE {TABLE} ENGINE = MergeTree ORDER BY tuple() AS SELECT number AS x FROM numbers({ROWS})"
    if name == "databend":
        create = f"CREATE TABLE {TABLE} AS SELECT number AS x FROM numbers({ROWS})"
    hooks.execute(writer, f"DROP TABLE IF EXISTS {TABLE}")
    hooks.execute(connection if name == "clickhouse-server" else writer, create)
    queries = [reader_query(name, hooks, connection) for _ in range(READERS)]
    stop = threading.Event()
    outcomes: list[Counter[str]] = [Counter() for _ in queries]

    def read(index: int) -> None:
        query, seen = queries[index], outcomes[index]
        while not stop.is_set():
            try:
                row = query()
                seen["ok" if row == (ROWS,) else f"wrong: {row}"] += 1
            except Exception as error:
                seen[f"error: {type(error).__name__}: {str(error)[:160]}"] += 1

    threads = [threading.Thread(target=read, args=(index,)) for index in range(READERS)]
    started = time.monotonic()
    for thread in threads:
        thread.start()
    swaps = 0
    writer_errors: Counter[str] = Counter()
    try:
        while (total := sum(sum(seen.values()) for seen in outcomes)) < READS and time.monotonic() - started < 2400:
            try:
                if profile_for(hooks.platform).shadow_swap:
                    hooks.clone_table(writer, TABLE, f"{TABLE}__shadow")
                    hooks.publish(writer, {TABLE: f"{TABLE}__shadow"})
                else:
                    hooks.execute(writer, "BEGIN TRANSACTION")
                    if swaps % 2:
                        hooks.execute(writer, f"DELETE FROM {TABLE}")
                        hooks.execute(writer, f"INSERT INTO {TABLE} SELECT * FROM range({ROWS})")
                    else:
                        hooks.execute(writer, f"DROP TABLE {TABLE}")
                        hooks.execute(writer, create)
                    hooks.execute(writer, "COMMIT")
                swaps += 1
            except Exception as error:
                writer_errors[f"{type(error).__name__}: {str(error)[:160]}"] += 1
                if sum(writer_errors.values()) > 20:
                    break
    finally:
        stop.set()
        for thread in threads:
            thread.join()
    merged = sum(outcomes, Counter())
    total = sum(merged.values())
    result = {
        "engine": name,
        "reads_overlapping_swaps": total,
        "swaps": swaps,
        "failed_reads": total - merged["ok"],
        "outcomes": dict(merged.most_common(8)),
        "writer_errors": dict(writer_errors.most_common(5)),
        "seconds": round(time.monotonic() - started, 1),
    }
    Path(report).write_text(json.dumps(result, indent=1), encoding="utf-8")
    print(json.dumps(result))
    return 0 if total >= READS and merged["ok"] == total and not writer_errors else 1


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
