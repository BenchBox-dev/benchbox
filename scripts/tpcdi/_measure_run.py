from __future__ import annotations

import json
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import psycopg

from benchbox.cli.main import cli
from benchbox.core.tpcdi import benchmark

compose, service, evidence = sys.argv[1], sys.argv[2], Path(sys.argv[3])
if compose == "-":
    cli.main(args=sys.argv[4:], prog_name="benchbox")
evidence.mkdir(parents=True, exist_ok=True)
container = subprocess.check_output(
    ["docker", "compose", "-f", compose, "ps", "-q", "--no-trunc", service], text=True
).strip()
group = Path(f"/sys/fs/cgroup/system.slice/docker-{container}.scope")
started = time.monotonic()
peaks: dict[str, int] = {}
at_peak: dict[str, int] = {}
latest: dict[str, int] = {}
stopped = threading.Event()


PATHS = "/var/lib/cedardb/data /tmp /dev/shm"
PROBE = (
    f"df -B1 {PATHS} /; echo --; du -sxb {PATHS} 2>&1; echo --; "
    "find /var/lib/cedardb /tmp /dev/shm -xdev -type f -size +1M -printf '%s %p\\n' 2>&1 | sort -rn | head -20"
)


def run(*command: str) -> str:
    completed = subprocess.run(command, capture_output=True, text=True, check=False, timeout=60)
    return completed.stdout + completed.stderr


def snapshot(label: str) -> str:
    free = shutil.disk_usage("/")
    return (
        f"=== {label} at {time.monotonic() - started:.1f}s runner disk used {free.used} free {free.free}\n"
        + run("docker", "exec", container, "sh", "-c", PROBE)
        + run("docker", "system", "df", "-v")
    )


def watch_storage() -> None:
    with (evidence / "storage-samples.log").open("w", encoding="utf-8") as log:
        while not stopped.wait(5):
            log.write(snapshot("sample"))
            log.flush()


original_execute = psycopg.Cursor.execute


def reporting_execute(cursor, query, *args, **kwargs):
    begun = time.monotonic()
    try:
        result = original_execute(cursor, query, *args, **kwargs)
        if "market_history_staging AS" in str(query):
            print(f"MARKET_HISTORY_STAGING {time.monotonic() - begun:.1f}s", flush=True)
        return result
    except psycopg.Error as error:
        report = evidence / "failed-statement.log"
        with report.open("a", encoding="utf-8") as log:
            log.write(f"{type(error).__name__} sqlstate={error.sqlstate}: {error}\n")
            log.write(f"--- statement\n{query}\n--- end statement\n")
            log.write(snapshot("at failure"))
            log.write(run("docker", "logs", "--tail", "300", container))
        raise


psycopg.Cursor.execute = reporting_execute


def sample() -> None:
    values = {name: int((group / f"memory.{name}").read_text(encoding="utf-8")) for name in ("current", "peak")}
    for line in (group / "memory.stat").read_text(encoding="utf-8").splitlines():
        key, value = line.split()
        if key in ("anon", "file", "shmem"):
            values[key] = int(value)
    for line in (group / "memory.events").read_text(encoding="utf-8").splitlines():
        key, value = line.split()
        if key in ("oom", "oom_kill"):
            values[key] = int(value)
    disk = shutil.disk_usage("/")
    values["disk_used"], values["disk_free"] = disk.used, disk.free
    latest.clear()
    latest.update(values)
    if values["current"] > peaks.get("current", 0):
        at_peak.update(values, seconds=round(time.monotonic() - started))
    for key, value in values.items():
        peaks[key] = max(peaks.get(key, 0), value)


def watch() -> None:
    with (evidence / "memory-samples.log").open("w", encoding="utf-8") as log:
        while not stopped.wait(1):
            try:
                sample()
            except OSError as error:
                log.write(f"{time.monotonic() - started:.0f} unreadable {error}\n")
                continue
            log.write(f"{time.monotonic() - started:.0f} {json.dumps(latest)}\n")
            log.flush()


original_audit = benchmark.run_audit


def timed_audit(connection, staging_dir, *, latest_batch, runtime):
    execute = runtime.hooks.execute

    def timed_execute(target, statement, *args, **kwargs):
        begun = time.monotonic()
        try:
            return execute(target, statement, *args, **kwargs)
        except BaseException as error:
            print(f"AUDIT_STATEMENT_FAILED {type(error).__name__}: {error}\n{statement}", flush=True)
            raise
        finally:
            elapsed = time.monotonic() - begun
            if elapsed >= 1:
                print(f"AUDIT_STATEMENT {elapsed:.1f}s {' '.join(str(statement).split())[:200]}", flush=True)

    runtime.hooks.execute = timed_execute
    begun = time.monotonic()
    try:
        return original_audit(connection, staging_dir, latest_batch=latest_batch, runtime=runtime)
    finally:
        runtime.hooks.execute = execute
        print(f"AUDIT_SECONDS {time.monotonic() - begun:.1f}", flush=True)


benchmark.run_audit = timed_audit
watcher = threading.Thread(target=watch, daemon=True)
watcher.start()
(evidence / "container-start.log").write_text(
    snapshot("start") + run("docker", "inspect", container) + run("docker", "logs", container), encoding="utf-8"
)
storage = threading.Thread(target=watch_storage, daemon=True)
storage.start()
status = 1
try:
    cli.main(args=sys.argv[4:], prog_name="benchbox")
except SystemExit as exit_request:
    status = exit_request.code or 0
finally:
    stopped.set()
    watcher.join()
    storage.join()
    (evidence / "server.log").write_text(run("docker", "logs", "--timestamps", container), encoding="utf-8")
    (evidence / "storage-end.log").write_text(snapshot("end"), encoding="utf-8")
    try:
        sample()
    except OSError as error:
        print("final sample unreadable", error)
    state = subprocess.check_output(
        ["docker", "inspect", "-f", "{{.State.OOMKilled}} {{.RestartCount}}", container], text=True
    ).strip()
    summary = {
        "exit": status,
        "wall_seconds": round(time.monotonic() - started, 1),
        "peaks_bytes": peaks,
        "at_current_peak_bytes": at_peak,
        "last_sample_bytes": latest,
        "oomkilled_restarts": state,
    }
    (evidence / "memory-summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print("MEASURE " + json.dumps(summary), flush=True)
sys.exit(status)
