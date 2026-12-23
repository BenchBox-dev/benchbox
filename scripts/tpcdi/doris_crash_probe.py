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


def crash_report(out: Path) -> list[str]:
    trace = out / "be.out"
    trace.unlink(missing_ok=True)
    for identifier in shell([*COMPOSE, "ps", "-aq"]).split():
        shell(["docker", "cp", f"{identifier}:/opt/apache-doris/be/log/be.out", str(trace)])
    lines = trace.read_text(encoding="utf-8", errors="replace").splitlines() if trace.is_file() else []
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
    adapter = DorisAdapter(
        host="localhost",
        port=19031,
        http_port=18030,
        be_http_port=18040,
        database=DATABASE,
    )
    spec = parse_ingest_spec(STEPS_BY_NAME["dim_broker"].path.read_text(encoding="utf-8"))
    exact = adapter.tpcdi_hooks().stream_headers(spec, str(full))
    plain = {key: value for key, value in exact.items() if key != "columns"}
    plain["columns"] = ",".join(NAMES)
    empty_text = out / "empty_text.csv"
    empty_text.write_text("1,2,first,last,,317,branch,office,phone\n", encoding="utf-8")
    empty_integer = out / "empty_integer.csv"
    empty_integer.write_text("1,,first,last,m,317,branch,office,phone\n", encoding="utf-8")
    on_text = {**exact, "columns": columns_header({"employeemi": "nullif(src_employeemi,'')"})}
    on_integer = {**exact, "columns": columns_header({"managerid": "nullif(src_managerid,'')"})}
    lax = {"strict_mode": "false"}
    cases: tuple[tuple[str, Path, dict[str, str], bool], ...] = (
        ("exact_one_real_row", first, exact, False),
        ("one_nullif_on_the_empty_text_field", empty_text, on_text, False),
        ("same_with_strict_off", empty_text, {**on_text, **lax}, False),
        ("same_into_all_text_table", empty_text, on_text, True),
        ("one_nullif_on_the_empty_integer_field", empty_integer, on_integer, False),
        ("renames_only_with_an_empty_text_field", empty_text, {**exact, "columns": columns_header({})}, False),
        ("empty_field_as_null_full", full, {**plain, "empty_field_as_null": "true"}, False),
        ("strict_off_full", full, {**exact, **lax}, False),
    )
    found: list[dict[str, object]] = []
    printed = False
    for name, path, headers, varchar_only in cases:
        restart()
        try:
            outcome = load(adapter, path, headers, varchar_only)
        except Exception as error:
            outcome = {"harness_error": str(error)[:600]}
        time.sleep(20)
        stack = crash_report(out)
        outcome.update(case=name, bytes=path.stat().st_size, crashed=bool(stack))
        print("PROBE", json.dumps(outcome, default=str), flush=True)
        if stack:
            outcome["stack"] = stack
            (out / f"{name}.server.log").write_text(shell([*COMPOSE, "logs", "--no-color"]), encoding="utf-8")
            if not printed:
                printed = True
                print("\n".join(stack), flush=True)
        found.append(outcome)
        (out / "probe.json").write_text(json.dumps(found, indent=1, default=str) + "\n", encoding="utf-8")
    shell([*COMPOSE, "down", "-v"])


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve())
