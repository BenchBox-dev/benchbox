from __future__ import annotations

import dataclasses
import datetime as dt
import json
import os
import random
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import trino

OUT = Path("probe")
COMPOSE = ["docker", "compose", "-f", "docker/trino/docker-compose.yml"]
STAGING = "market_history_staging"
SOURCE = Path("benchbox/core/tpcdi/etl/historical/fact_market_history.sql")
OFFSET = "date_diff('day', date_add('day', 1, date_add('year', -1, {column})), {column}) * INTERVAL '1' DAY"
FRAME = re.compile(r"RANGE BETWEEN INTERVAL '[^']*'(?: [A-Z]+)? PRECEDING", re.IGNORECASE)


def shell(command: list[str]) -> str:
    done = subprocess.run(command, capture_output=True, text=True)
    return done.stdout + done.stderr


def container() -> str:
    return shell([*COMPOSE, "ps", "-aq", "trino"]).strip().splitlines()[-1]


def server_evidence(label: str, since: float) -> None:
    identifier = container()
    state = shell(
        [
            "docker",
            "inspect",
            "--format",
            "{{json .State.OOMKilled}} restarts={{.RestartCount}} exit={{.State.ExitCode}} "
            "status={{.State.Status}} started={{.State.StartedAt}} limit={{.HostConfig.Memory}}",
            identifier,
        ]
    )
    events = shell(
        [
            "docker",
            "events",
            "--since",
            str(int(since)),
            "--until",
            str(int(time.time()) + 1),
            "--filter",
            f"container={identifier}",
            "--filter",
            "event=oom",
            "--filter",
            "event=die",
            "--filter",
            "event=restart",
            "--format",
            '{{.Time}} {{.Action}} exit={{index .Actor.Attributes "exitCode"}}',
        ]
    )
    kernel = [
        line
        for line in shell(["sudo", "-n", "dmesg"]).splitlines()
        if re.search("oom-kill|Killed process|Out of memory", line)
    ]
    logs = shell([*COMPOSE, "logs", "--no-color", "--tail", "400", "trino"])
    (OUT / f"{label}.server.log").write_text(logs, encoding="utf-8")
    print(f"EVIDENCE {label} inspect: {state.strip()}")
    print(f"EVIDENCE {label} events: {events.strip() or 'none'}")
    print(f"EVIDENCE {label} kernel: {kernel[-5:] or 'none'}")
    marked = [
        line
        for line in logs.splitlines()
        if re.search("OutOfMemory|ExceededMemory|exceeded .*memory|Terminating|ERROR", line)
    ]
    for line in (marked[-15:] or []) + logs.splitlines()[-15:]:
        print(f"LOG {label} {line[:300]}")


class MemorySampler:
    def __init__(self, identifier: str) -> None:
        self.identifier = identifier
        self.peak = 0
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self.sample, daemon=True)

    def sample(self) -> None:
        while not self.stopped.is_set():
            shown = shell(["docker", "exec", self.identifier, "cat", "/sys/fs/cgroup/memory.peak"]).strip()
            if shown.isdigit():
                self.peak = max(self.peak, int(shown))
            self.stopped.wait(2)

    def __enter__(self) -> MemorySampler:
        self.thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.stopped.set()
        self.thread.join()


def stage() -> None:
    from benchbox.cli.app import main

    original = trino.dbapi.Cursor.execute

    def execute(cursor: Any, operation: str, params: Any = None) -> Any:
        head = operation.lstrip().upper()
        if head.startswith("CREATE") and STAGING.upper() in head.split(" AS", 1)[0]:
            session = cursor._request._client_session
            (OUT / "staging.json").write_text(
                json.dumps({"sql": operation, "catalog": session.catalog, "schema": session.schema}), encoding="utf-8"
            )
            print("STAGE reached market_history_staging", flush=True)
            os._exit(0)
        return original(cursor, operation, params)

    trino.dbapi.Cursor.execute = execute
    sys.argv = [
        "benchbox",
        "run",
        "--platform",
        "trino",
        "--benchmark",
        "tpcdi",
        "--scale",
        "3",
        "--phases",
        "generate,load,power",
        "--platform-option",
        "port=18080",
        "--platform-option",
        "catalog=iceberg",
        "--non-interactive",
        "--timeout",
        "7200",
    ]
    main()
    raise SystemExit("the load ended without reaching market_history_staging")


def native_statement(rendered: str) -> str:
    from benchbox.core.tpcdi.etl.render import render_sql
    from benchbox.core.tpcdi.platform_profile import profile_for

    profile = profile_for("trino")
    assert profile is not None
    source = SOURCE.read_text(encoding="utf-8")
    with_rule = render_sql(source, profile)[0]
    rewrites = tuple(rule for rule in profile.etl_rewrites if rule[0] != "range_windows_to_self_join")
    without_rule = render_sql(source, dataclasses.replace(profile, etl_rewrites=rewrites))[0]
    print(
        f"NATIVE rendered statement matches the executed self-join apart from the rule: {with_rule in rendered or rendered in with_rule}"
    )
    statement, count = FRAME.subn(f"RANGE BETWEEN {OFFSET.format(column='dm_date')} PRECEDING", without_rule)
    if not count:
        raise SystemExit(f"no frame to replace in: {without_rule}")
    (OUT / "native.sql").write_text(statement, encoding="utf-8")
    return statement


def connect(catalog: str, schema: str) -> Any:
    return trino.dbapi.connect(host="localhost", port=18080, user="benchbox", catalog=catalog, schema=schema)


def query(connection: Any, sql: str) -> list[list[Any]]:
    cursor = connection.cursor()
    cursor.execute(sql)
    return cursor.fetchall()


def rows() -> list[tuple[str, dt.date, str, str]]:
    random.seed(7)
    first = dt.date(1995, 1, 1)
    days = [first + dt.timedelta(days=offset) for offset in range((dt.date(2005, 12, 31) - first).days + 1)]
    edges = {
        dt.date(1996, 2, 29),
        dt.date(1997, 2, 28),
        dt.date(1997, 3, 1),
        dt.date(2000, 2, 29),
        dt.date(2001, 2, 28),
        dt.date(2001, 3, 1),
        dt.date(2004, 2, 29),
        dt.date(2005, 2, 28),
    }
    built = []
    for day in days:
        built.append(("dense", day, f"{random.uniform(1, 500):.2f}", f"{random.uniform(1, 500):.2f}"))
        built.append(("ties", day, f"{random.choice((5, 6, 7))}.00", f"{random.choice((1, 2, 3))}.00"))
        if day in edges or random.random() < 0.02:
            built.append(("gaps", day, f"{random.uniform(1, 500):.2f}", f"{random.uniform(1, 500):.2f}"))
    built += [("ties", day, "9.00", "0.50") for day in days[::97]]
    return built


WINDOW_SQL = """
SELECT symb, d, high, low,
  max(high) OVER w AS wh,
  {max_by}(d, CAST(high * 100 AS BIGINT) * 100000000 - date_diff('day', DATE '1800-01-01', d)) OVER w AS wh_date,
  min(low) OVER w AS wl,
  {min_by}(d, CAST(low * 100 AS BIGINT) * 100000000 + date_diff('day', DATE '1800-01-01', d)) OVER w AS wl_date,
  count(*) OVER w AS n
FROM probe_rows
WINDOW w AS (PARTITION BY symb ORDER BY d RANGE BETWEEN {frame} PRECEDING AND CURRENT ROW)
ORDER BY symb, d, high, low
"""
CREATE_ROWS = "CREATE TABLE {name} (symb VARCHAR, d DATE, high DECIMAL(8, 2), low DECIMAL(8, 2))"


def semantics() -> None:
    import duckdb

    data = rows()
    local = duckdb.connect()
    local.execute(CREATE_ROWS.format(name="probe_rows"))
    local.executemany("INSERT INTO probe_rows VALUES (?, ?, ?, ?)", data)
    expected = local.execute(
        WINDOW_SQL.format(max_by="arg_max", min_by="arg_min", frame="INTERVAL '1 year -1 day'")
    ).fetchall()

    server = connect("memory", "default")
    query(server, "DROP TABLE IF EXISTS probe_rows")
    query(server, CREATE_ROWS.format(name="probe_rows"))
    for start in range(0, len(data), 1000):
        values = ", ".join(
            f"('{symb}', DATE '{day}', DECIMAL '{high}', DECIMAL '{low}')"
            for symb, day, high, low in data[start : start + 1000]
        )
        query(server, f"INSERT INTO probe_rows VALUES {values}")
    frames = {
        "per-row-expression": OFFSET.format(column="d"),
        "column": "offset_days",
    }
    for label, frame in frames.items():
        sql = WINDOW_SQL.format(max_by="max_by", min_by="min_by", frame=frame)
        if label == "column":
            sql = sql.replace(
                "FROM probe_rows\n", f"FROM (SELECT *, {OFFSET.format(column='d')} AS offset_days FROM probe_rows)\n"
            )
        try:
            actual = query(server, sql)
        except Exception as error:
            print(f"SEMANTICS {label}: ERROR {str(error)[:600]}")
            continue
        normal = [[str(value) for value in row] for row in actual]
        wanted = [[str(value) for value in row] for row in expected]
        different = [(a, b) for a, b in zip(normal, wanted) if a != b]
        print(
            f"SEMANTICS {label}: trino={len(normal)} duckdb={len(wanted)} differing={len(different)} "
            f"first={different[:3]}"
        )
        by_key = {(row[0], row[1]): row for row in normal}
        for symb in ("dense", "gaps"):
            for day in ("1997-02-28", "1997-03-01", "2000-02-29", "2001-02-28", "2001-03-01", "2005-02-28"):
                if (symb, day) in by_key:
                    print(f"EDGE {label} {by_key[symb, day]}")


def variant(label: str) -> None:
    staged = json.loads((OUT / "staging.json").read_text(encoding="utf-8"))
    statement = staged["sql"] if label == "selfjoin" else native_statement(staged["sql"])
    table = f"{STAGING}_{label}"
    statement, count = re.subn(rf"\b{STAGING}\b", table, statement, count=1, flags=re.IGNORECASE)
    assert count == 1
    print(shell([*COMPOSE, "restart", "trino"]).strip())
    print(shell([*COMPOSE, "up", "-d", "--wait", "trino"]).strip())
    started = time.time()
    outcome = "ok"
    began = time.monotonic()
    with MemorySampler(container()) as sampler:
        try:
            connection = connect(staged["catalog"], staged["schema"])
            query(connection, f"DROP TABLE IF EXISTS {table}")
            began = time.monotonic()
            query(connection, statement)
        except Exception as error:
            outcome = f"ERROR {type(error).__name__}: {str(error)[:600]}"
        elapsed = time.monotonic() - began
    print(f"SF3 {label}: {outcome} seconds={elapsed:.1f} peak_bytes={sampler.peak}")
    time.sleep(10)
    server_evidence(label, started)


def compare() -> None:
    staged = json.loads((OUT / "staging.json").read_text(encoding="utf-8"))
    print(shell([*COMPOSE, "up", "-d", "--wait", "trino"]).strip())
    connection = connect(staged["catalog"], staged["schema"])
    first, second = f"{STAGING}_native", f"{STAGING}_selfjoin"
    try:
        for left, right in ((first, second), (second, first)):
            counted = query(connection, f"SELECT count(*) FROM (SELECT * FROM {left} EXCEPT SELECT * FROM {right})")
            total = query(connection, f"SELECT count(*) FROM {left}")
            print(f"COMPARE {left} rows={total[0][0]} not_in_other={counted[0][0]}")
    except Exception as error:
        print(f"COMPARE not possible: {str(error)[:300]}")


def main() -> None:
    OUT.mkdir(exist_ok=True)
    step = sys.argv[1]
    if step == "stage":
        started = time.time()
        (OUT / "stage.started").write_text(str(started), encoding="utf-8")
        stage()
    elif step == "stage-evidence":
        server_evidence("stage", float((OUT / "stage.started").read_text(encoding="utf-8")))
    elif step == "semantics":
        semantics()
    elif step == "compare":
        compare()
    else:
        variant(step)


if __name__ == "__main__":
    main()
