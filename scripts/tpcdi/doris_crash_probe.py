#!/usr/bin/env python3
from __future__ import annotations

import json
import logging
import subprocess
import sys
import time
from pathlib import Path

from benchbox.core.tpcdi.benchmark import TPCDIBenchmark
from benchbox.core.tpcdi.etl.ingest_spec import parse_ingest_spec
from benchbox.core.tpcdi.etl.staging import STEPS_BY_NAME
from benchbox.platforms.doris import DorisAdapter

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ["docker", "compose", "-f", str(ROOT / "docker" / "doris" / "docker-compose.yml")]
DATABASE = "tpcdi_crash_probe"
NAMES = (
    "employeeid",
    "managerid",
    "employeefirstname",
    "employeelastname",
    "employeemi",
    "employeejobcode",
    "employeebranch",
    "employeeoffice",
    "employeephone",
)
SYNTHETIC = "1,2,first,last,m,317,branch,office,phone\n"


def shell(command: list[str]) -> str:
    done = subprocess.run(command, capture_output=True, text=True, errors="replace")
    return done.stdout + done.stderr


def restart() -> None:
    shell([*COMPOSE, "down", "-v"])
    for attempt in range(3):
        done = subprocess.run([*COMPOSE, "up", "-d", "--wait", "--wait-timeout", "600"])
        if not done.returncode:
            return
        time.sleep(60 * (attempt + 1))
    raise RuntimeError("Doris did not start")


def crash_report() -> list[str]:
    lines = shell([*COMPOSE, "logs", "--no-color"]).splitlines()
    for number, line in enumerate(lines):
        if "SIGSEGV" in line:
            return [entry[:300] for entry in lines[max(0, number - 8) : number + 25]]
    return []


def columns_header(mappings: dict[str, str]) -> str:
    sources = [f"src_{name}" for name in NAMES]
    return ",".join([*sources, *(f"{name}={mappings.get(name, f'src_{name}')}" for name in NAMES)])


def load(adapter: DorisAdapter, path: Path, headers: dict[str, str], varchar_only: bool) -> dict[str, object]:
    connection = adapter.create_connection()
    hooks = adapter.tpcdi_hooks()
    spec = parse_ingest_spec(STEPS_BY_NAME["dim_broker"].path.read_text(encoding="utf-8"))
    columns = hooks.staging_columns(spec)
    if varchar_only:
        columns = [(name, hooks.text_type) for name, _ in columns]
    hooks.create_staging_table(connection, "broker", columns)
    outcome: dict[str, object] = {}
    try:
        hooks.stream_load("broker", headers, str(path))
        outcome["loaded"] = "ok"
        nulls = ", ".join(f"count({name})" for name in NAMES)
        outcome["non_null_counts"] = list(
            hooks.execute(connection, f"SELECT count(*), {nulls} FROM broker").fetchall()[0]
        )
    except Exception as error:
        outcome["error"] = str(error)[:600]
    return outcome


def main(out: Path) -> None:
    logging.basicConfig(level=logging.WARNING)
    out.mkdir(parents=True, exist_ok=True)
    data = TPCDIBenchmark(scale_factor=0.01, output_dir=out / "data").generate_source_data().output_dir
    full = Path(data) / "Batch1" / "HR.csv"
    first = out / "one.csv"
    first.write_bytes(full.read_bytes().split(b"\n", 1)[0] + b"\n")
    synthetic = out / "synthetic.csv"
    synthetic.write_text(SYNTHETIC, encoding="utf-8")
    adapter = DorisAdapter(
        host="localhost",
        port=19031,
        http_port=18030,
        be_http_port=18040,
        database=DATABASE,
    )
    spec = parse_ingest_spec(STEPS_BY_NAME["dim_broker"].path.read_text(encoding="utf-8"))
    exact = adapter.tpcdi_hooks().stream_headers(spec, str(full))
    nullif_all = {name: f"nullif(src_{name},'')" for name in NAMES}
    plain = {key: value for key, value in exact.items() if key != "columns"}
    plain["columns"] = ",".join(NAMES)
    cases: tuple[tuple[str, Path, dict[str, str], bool], ...] = (
        ("exact_full", full, exact, False),
        ("exact_one_row", first, exact, False),
        ("exact_synthetic_row", synthetic, exact, False),
        ("strict_off_full", full, {**exact, "strict_mode": "false"}, False),
        ("no_expressions_full", full, plain, False),
        ("renames_only_one_row", synthetic, {**exact, "columns": columns_header({})}, False),
        (
            "one_nullif_on_text_one_row",
            synthetic,
            {**exact, "columns": columns_header({"employeemi": nullif_all["employeemi"]})},
            False,
        ),
        (
            "one_nullif_on_integer_one_row",
            synthetic,
            {**exact, "columns": columns_header({"employeeid": nullif_all["employeeid"]})},
            False,
        ),
        ("exact_all_text_table_one_row", synthetic, exact, True),
    )
    found: list[dict[str, object]] = []
    fresh = False
    for name, path, headers, varchar_only in cases:
        if not fresh:
            restart()
        outcome = load(adapter, path, headers, varchar_only)
        stack = crash_report()
        fresh = False
        outcome.update(case=name, bytes=path.stat().st_size, crashed=bool(stack))
        if stack:
            outcome["stack"] = stack
            logs = shell([*COMPOSE, "logs", "--no-color"])
            (out / f"{name}.server.log").write_text(logs, encoding="utf-8")
        else:
            connection = adapter.create_connection()
            adapter.tpcdi_hooks().execute(connection, "DROP TABLE IF EXISTS broker FORCE")
            fresh = True
        found.append(outcome)
        print("PROBE", json.dumps({key: value for key, value in outcome.items() if key != "stack"}, default=str))
        if stack and len([case for case in found if case["crashed"]]) == 1:
            print("\n".join(stack))
    shell([*COMPOSE, "down", "-v"])
    (out / "probe.json").write_text(json.dumps(found, indent=1, default=str) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve())
