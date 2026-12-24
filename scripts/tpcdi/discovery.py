#!/usr/bin/env python3
from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
import threading
import time
import traceback
from importlib import metadata
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts" / "tpcdi"
EVIDENCE_ENV = "BENCHBOX_TPCDI_DISCOVERY_EVIDENCE"
CELL_TIMEOUT_SECONDS = 1500
STATEMENT_TIMEOUT_SECONDS = 300
PROBE_ENV = "BENCHBOX_TPCDI_PROBE"
PROBE_LOAD_LIMIT_SECONDS = 3600
PROBE_AUDIT_LIMIT_SECONDS = 1800
PROBE_CELL_TIMEOUT_SECONDS = 7200
PROBE_CLIENT_TIMEOUT_SECONDS = 7200

ENGINES: dict[str, tuple[str, tuple[tuple[str, tuple[str, ...]], ...]]] = {
    "doris": (
        "doris",
        (
            ("default", ("port=19031", "http_port=18030", "be_http_port=18040")),
            ("keep_going", ("port=19031", "http_port=18030", "be_http_port=18040")),
        ),
    ),
    "starrocks": (
        "starrocks",
        (
            ("default", ("port=19030", "http_port=18040")),
            ("keep_going", ("port=19030", "http_port=18040")),
        ),
    ),
}

MIN_BY_ROWS = "SELECT 1 AS d, CAST('7.51' AS DECIMAL(8,2)) AS x UNION ALL SELECT 2, CAST('7.28' AS DECIMAL(8,2))"
MIN_BY_FORMS = (
    "MIN_BY(d, x) AS decimal_key, MIN_BY(d, CAST(x AS DOUBLE)) AS double_key, "
    "MIN_BY(d, CAST(x * 100 AS BIGINT)) AS bigint_key, "
    "MIN_BY(d, CAST(x * 100 AS BIGINT) * 100000000 + d) AS composite_key, "
    "MIN_BY(d, CAST(CAST(x * 100 AS BIGINT) * 100000000 + d AS DOUBLE)) AS composite_double_key, "
    "MIN(CAST(x * 100 AS BIGINT)) AS low, MAX(CAST(x * 100 AS BIGINT)) AS high"
)

ATOMIC_PROBES: dict[str, tuple[str, ...]] = {
    "doris": (
        'CREATE TABLE tpcdi_probe_a PROPERTIES ("replication_num"="1") AS SELECT 1 AS x',
        'CREATE TABLE tpcdi_probe_b PROPERTIES ("replication_num"="1") AS SELECT 2 AS x',
        "ALTER TABLE tpcdi_probe_a REPLACE WITH TABLE tpcdi_probe_b",
        "SELECT @@version_comment",
        f"SELECT {MIN_BY_FORMS} FROM ({MIN_BY_ROWS}) AS t",
        f'CREATE TABLE tpcdi_probe_min PROPERTIES ("replication_num"="1") AS {MIN_BY_ROWS}',
        f"SELECT {MIN_BY_FORMS} FROM tpcdi_probe_min",
        f"EXPLAIN VERBOSE SELECT {MIN_BY_FORMS} FROM tpcdi_probe_min",
    ),
    "starrocks": (
        'CREATE TABLE tpcdi_probe_a PROPERTIES ("replication_num"="1") AS SELECT 1 AS x',
        'CREATE TABLE tpcdi_probe_b PROPERTIES ("replication_num"="1") AS SELECT 2 AS x',
        "ALTER TABLE tpcdi_probe_a SWAP WITH tpcdi_probe_b",
        "SELECT current_version()",
    ),
}


class NoRows:
    def fetchall(self) -> list[tuple[object, ...]]:
        return []

    def fetchone(self) -> tuple[object, ...]:
        return (None,)


def first_lines(value: object, limit: int = 1500) -> str:
    return str(value)[:limit]


def emit(record: dict[str, object]) -> None:
    with Path(os.environ[EVIDENCE_ENV]).open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, default=str) + "\n")


def statement_timed_out(number: int, sql: str) -> None:
    emit(
        {
            "kind": "statement_timeout",
            "number": number,
            "seconds": STATEMENT_TIMEOUT_SECONDS,
            "statement": sql[:4000],
            "container_cpu": shell(["docker", "stats", "--no-stream", "--format", "{{.Name}} {{.CPUPerc}}"]).stdout,
        }
    )
    os._exit(124)


def probe_limit(stage: str, seconds: int) -> threading.Timer:
    def expire() -> None:
        emit({"kind": "limit_reached", "stage": stage, "seconds": seconds})
        os._exit(124)

    timer = threading.Timer(seconds, expire)
    timer.daemon = True
    timer.start()
    return timer


def patch_for_probe() -> None:
    import pymysql

    from benchbox.core.tpcdi import platform_power
    from benchbox.core.tpcdi.audit import run_audit

    connect = pymysql.connect
    historical = platform_power.run_historical_load

    def patient_connect(*args, **kwargs):
        for name in ("read_timeout", "write_timeout"):
            if kwargs.get(name):
                emit({"kind": "client_timeout_raised", "setting": name, "from": kwargs[name]})
                kwargs[name] = PROBE_CLIENT_TIMEOUT_SECONDS
        return connect(*args, **kwargs)

    def historical_only(connection, staging_dir, *, allow_third_party_extensions, runtime=None):
        emit({"kind": "stage_start", "stage": "historical_load", "at": time.time()})
        limit = probe_limit("historical_load", PROBE_LOAD_LIMIT_SECONDS)
        started = time.monotonic()
        historical(connection, staging_dir, allow_third_party_extensions=allow_third_party_extensions, runtime=runtime)
        limit.cancel()
        emit({"kind": "stage_done", "stage": "historical_load", "seconds": time.monotonic() - started})
        emit({"kind": "stage_start", "stage": "audit", "at": time.time()})
        limit = probe_limit("audit", PROBE_AUDIT_LIMIT_SECONDS)
        started = time.monotonic()
        outcome = run_audit(connection, staging_dir, latest_batch=1, runtime=runtime)
        limit.cancel()
        emit(
            {
                "kind": "stage_done",
                "stage": "audit",
                "seconds": time.monotonic() - started,
                "checks": len(outcome.results),
                "not_ok": sum(r.result != "OK" for r in outcome.results),
            }
        )
        os._exit(0)

    pymysql.connect = patient_connect
    platform_power.run_historical_load = historical_only


def atomic_probe(execute, hooks, connection: object) -> None:
    for statement in ATOMIC_PROBES.get(hooks.platform, ()):
        try:
            rows = execute(hooks, connection, statement).fetchall()
            emit({"kind": "probe", "statement": statement, "ok": True, "rows": rows})
        except Exception as error:
            emit({"kind": "probe", "statement": statement, "ok": False, "error": first_lines(error)})
    for name in ("tpcdi_probe_a", "tpcdi_probe_b", "tpcdi_probe_min"):
        try:
            execute(hooks, connection, f"DROP TABLE IF EXISTS {name}").fetchall()
        except Exception:
            pass


def observing_audit(run_audit, export_warehouse):
    def observed_audit(connection, staging_dir, *, latest_batch, runtime=None):
        started = time.monotonic()
        try:
            outcome = run_audit(connection, staging_dir, latest_batch=latest_batch, runtime=runtime)
        except Exception as error:
            emit({"kind": "audit_error", "seconds": time.monotonic() - started, "error": first_lines(error)})
            try:
                export_warehouse(runtime, connection)
                emit({"kind": "export_after_audit_error", "ok": True})
            except Exception as export_error:
                emit({"kind": "export_after_audit_error", "ok": False, "error": first_lines(export_error)})
            raise
        emit(
            {
                "kind": "audit",
                "seconds": time.monotonic() - started,
                "total": len(outcome.results),
                "not_ok": [
                    {"test": r.test, "batch": r.batch, "result": r.result, "evaluable": r.evaluable}
                    for r in outcome.results
                    if r.result != "OK"
                ],
            }
        )
        return outcome

    return observed_audit


def record_file_load(relation: str, spec, paths, seconds: float) -> None:
    lines = 0
    for path in paths:
        with open(path, "rb") as source:
            lines += sum(1 for _ in source) - bool(spec.header)
    size = sum(os.path.getsize(path) for path in paths)
    record = {"kind": "file_load", "relation": relation, "files": len(paths), "bytes": size, "lines": lines}
    emit({**record, "ended": time.time(), "seconds": round(seconds, 3)})


def cell(argv: list[str]) -> None:
    from benchbox.core.tpcdi import benchmark as tpcdi_benchmark
    from benchbox.core.tpcdi.database_hooks import DatabaseAPIHooks
    from benchbox.core.tpcdi.export import export_warehouse
    from benchbox.platforms.mysql_wire_tpcdi import MySqlWireTPCDIHooks

    execute = MySqlWireTPCDIHooks.execute
    load_files = DatabaseAPIHooks.load_files
    run_audit = tpcdi_benchmark.run_audit
    probing = bool(os.environ.get(PROBE_ENV))
    state = {"probed": probing, "count": 0}
    if probing:
        patch_for_probe()

    def observed_execute(self, connection, sql, parameters=None):
        state["count"] += 1
        number = state["count"]
        inflight = Path(os.environ[EVIDENCE_ENV]).with_name(f"inflight-{threading.get_ident()}.json")
        inflight.write_text(
            json.dumps({"number": number, "started": time.time(), "statement": sql[:4000]}), encoding="utf-8"
        )
        watchdog = threading.Timer(STATEMENT_TIMEOUT_SECONDS, statement_timed_out, (number, sql))
        watchdog.daemon = True
        if not probing:
            watchdog.start()
        started = time.monotonic()
        try:
            result = execute(self, connection, sql, parameters)
            elapsed = time.monotonic() - started
            if probing:
                emit(
                    {
                        "kind": "statement",
                        "number": number,
                        "ended": time.time(),
                        "seconds": round(elapsed, 3),
                        "rows": getattr(result, "rowcount", None),
                        "statement": sql[:300],
                    }
                )
            elif elapsed > 20:
                emit({"kind": "slow_statement", "number": number, "seconds": elapsed, "statement": sql[:600]})
            inflight.unlink()
            return result
        except Exception as error:
            frames = traceback.extract_stack()[-12:-1]
            emit(
                {
                    "kind": "statement_error",
                    "number": number,
                    "statement": sql[:4000],
                    "error": first_lines(error),
                    "type": type(error).__name__,
                    "stack": [f"{Path(f.filename).name}:{f.lineno}:{f.name}" for f in frames],
                }
            )
            tracking = re.search(r"select tracking_log from \S+ where job_id=\d+", str(error))
            if tracking:
                try:
                    rows = execute(self, connection, tracking[0]).fetchall()
                    emit({"kind": "tracking_log", "number": number, "rows": [first_lines(row) for row in rows]})
                except Exception as tracking_error:
                    emit({"kind": "tracking_log", "number": number, "error": first_lines(tracking_error)})
            if os.environ.get("BENCHBOX_TPCDI_KEEP_GOING"):
                return NoRows()
            raise
        finally:
            watchdog.cancel()
            if not state["probed"]:
                state["probed"] = True
                atomic_probe(execute, self, connection)

    def observed_load(self, connection, relation, spec, paths):
        started = time.monotonic()
        try:
            result = load_files(self, connection, relation, spec, paths)
            if probing:
                record_file_load(relation, spec, paths, time.monotonic() - started)
            return result
        except Exception as error:
            emit({"kind": "ingest_error", "relation": relation, "error": first_lines(error)})
            raise

    MySqlWireTPCDIHooks.execute = observed_execute
    DatabaseAPIHooks.load_files = observed_load
    tpcdi_benchmark.run_audit = observing_audit(run_audit, export_warehouse)

    from benchbox.cli.app import main

    sys.argv = ["benchbox", *argv]
    main()


def shell(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, capture_output=True, text=True, errors="replace", **kwargs)


def strict_render(platform: str) -> dict[str, object]:
    sys.path.insert(0, str(ROOT))
    from tests.unit.core.tpcdi.test_sql_candidate_profiles import renderers

    units = renderers(platform)
    failures = {}
    for name, render in units.items():
        try:
            render()
        except Exception as error:
            failures[name] = first_lines(error, 400)
    return {"units": len(units), "failures": failures}


def compose(service: str, *args: str) -> subprocess.CompletedProcess[str]:
    return shell(["docker", "compose", "-f", str(ROOT / "docker" / service / "docker-compose.yml"), *args])


def sample_container_memory(
    service: str, stop: threading.Event, seen: dict[str, int], series: Path | None = None
) -> None:
    while not stop.wait(3):
        for identifier in compose(service, "ps", "-q").stdout.split():
            shown = shell(["docker", "exec", identifier, "cat", "/sys/fs/cgroup/memory.current"])
            if shown.returncode == 0:
                seen["max_current_bytes"] = max(seen.get("max_current_bytes", 0), int(shown.stdout))
                if series is not None:
                    with series.open("a", encoding="utf-8") as stream:
                        stream.write(f"{time.time():.0f} {int(shown.stdout)}\n")
            events = shell(["docker", "exec", identifier, "cat", "/sys/fs/cgroup/memory.events"])
            for line in events.stdout.splitlines():
                name, _, value = line.partition(" ")
                if name.startswith("oom"):
                    seen[name] = max(seen.get(name, 0), int(value))


def failure_evidence(service: str, since: int, out: Path) -> dict[str, object]:
    events = shell(
        ["docker", "events", "--since", str(since), "--until", str(int(time.time()) + 1)]
        + [
            "--filter",
            "event=oom",
            "--filter",
            "event=die",
            "--format",
            "{{.Time}} {{.Action}} {{json .Actor.Attributes}}",
        ]
    )
    kernel = shell(["sudo", "-n", "dmesg"])
    found: dict[str, object] = {
        "docker_events": events.stdout.splitlines()[-10:],
        "kernel_oom": [line for line in kernel.stdout.splitlines() if re.search("oom-kill|Killed process", line)][-10:],
    }
    if service == "doris":
        for identifier in compose(service, "ps", "-aq").stdout.split():
            shell(["docker", "cp", f"{identifier}:/opt/apache-doris/be/log/be.out", str(out / "be.out")])
        if (out / "be.out").is_file():
            found["be_out_tail"] = (out / "be.out").read_text(encoding="utf-8", errors="replace").splitlines()[-60:]
    return found


def container_evidence(service: str) -> list[dict[str, object]]:
    containers = []
    for identifier in compose(service, "ps", "-aq").stdout.split():
        inspected = json.loads(shell(["docker", "inspect", identifier]).stdout)[0]
        image = json.loads(shell(["docker", "image", "inspect", inspected["Image"]]).stdout or "[{}]")[0]
        record: dict[str, object] = {
            "image": inspected["Config"]["Image"],
            "digests": image.get("RepoDigests"),
            "oom_killed": inspected["State"]["OOMKilled"],
            "status": inspected["State"]["Status"],
            "restarts": inspected["RestartCount"],
            "limit_bytes": inspected["HostConfig"]["Memory"],
        }
        for name in ("memory.peak", "memory.events"):
            shown = shell(["docker", "exec", identifier, "cat", f"/sys/fs/cgroup/{name}"])
            record[name] = shown.stdout.strip() if shown.returncode == 0 else shown.stderr.strip()
        containers.append(record)
    return containers


def run_cell(
    out: Path,
    platform: str,
    options: tuple[str, ...],
    candidate: bool,
    keep_going: bool = False,
    scale: str = "0.01",
    timeout: int = CELL_TIMEOUT_SECONDS,
) -> dict[str, object]:
    out.mkdir(parents=True)
    evidence = out / "evidence.jsonl"
    evidence.touch()
    environment = dict(
        os.environ,
        BENCHBOX_RESULTS_DIR=str(out / "results"),
        BENCHBOX_TPCDI_WAREHOUSE_EXPORT=str(out / "export"),
        PYTHONUNBUFFERED="1",
    )
    environment[EVIDENCE_ENV] = str(evidence)
    if keep_going:
        environment["BENCHBOX_TPCDI_KEEP_GOING"] = "1"
    if candidate:
        environment["BENCHBOX_TPCDI_CANDIDATE"] = platform
    command = [sys.executable, str(Path(__file__).resolve()), "cell", "run", "--platform", platform]
    command += [
        "--mode",
        "sql",
        "--benchmark",
        "tpcdi",
        "--scale",
        scale,
        "--phases",
        "generate,load,power",
        "--non-interactive",
    ]
    for option in options:
        command += ["--platform-option", option]
    scratch = out / "cwd"
    scratch.mkdir()
    started = time.monotonic()
    with (out / "cell.log").open("w", encoding="utf-8") as log:
        process = subprocess.Popen(
            command, cwd=scratch, env=environment, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT
        )
        try:
            status: int | str = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
            status = "timeout"
    text = (out / "cell.log").read_text(encoding="utf-8", errors="replace")
    records = [json.loads(line) for line in evidence.read_text(encoding="utf-8").splitlines()]
    results = []
    for path in sorted((out / "results").rglob("*.json")):
        payload = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(payload, dict) and "phases" in payload:
            results.append(
                {key: payload.get(key) for key in ("execution", "phases", "summary", "validation", "tpcdi", "errors")}
            )
    return {
        "exit": status,
        "wall_seconds": round(time.monotonic() - started, 1),
        "exported": (out / "export" / "manifest.json").is_file(),
        "inflight": [json.loads(path.read_text(encoding="utf-8")) for path in sorted(out.glob("inflight-*.json"))],
        "stages": sorted(set(re.findall(r"Running the TPC-DI [^\n\[]+", text))),
        "evidence": records,
        "results": results,
        "out_of_memory_lines": [line[:300] for line in text.splitlines() if "OutOfMemory" in line][:5],
        "log_tail": text.splitlines()[-60:],
    }


def compare(reference: Path, other: Path, out: Path) -> dict[str, object]:
    spec = importlib.util.spec_from_file_location("compare_cross_engine", SCRIPTS / "compare_cross_engine.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    database = module.load_reference(reference, out / "reference.duckdb")
    command = [sys.executable, str(SCRIPTS / "compare_warehouses.py"), str(database), str(other)]
    command += ["--left-name", "duckdb", "--right-name", "candidate"]
    plain = shell([*command, "--json", str(out / "diff.json")])
    audited = shell([*command, "--audit"])
    return {
        "exit": plain.returncode,
        "output": (plain.stdout + plain.stderr).splitlines()[:150],
        "duckdb_audit_exit": audited.returncode,
        "duckdb_audit_output": (audited.stdout + audited.stderr).splitlines()[-60:],
        "dimessages_one_sided_groups": one_sided_message_groups(reference, other),
    }


def one_sided_message_groups(reference: Path, other: Path) -> list[dict[str, object]]:
    import duckdb

    groups = (
        "SELECT batchid, messagetype, messagesource, messagetext, "
        "CASE WHEN messagetype NOT LIKE 'Visibility%' THEN CAST(messagedata AS VARCHAR) END AS messagedata, "
        "count(*) AS n FROM read_parquet('{}') GROUP BY ALL"
    )
    on = " AND ".join(
        f"l.{name} IS NOT DISTINCT FROM r.{name}"
        for name in ("batchid", "messagetype", "messagesource", "messagetext", "messagedata")
    )
    result = duckdb.sql(
        "SELECT COALESCE(l.batchid, r.batchid) AS batchid, COALESCE(l.messagetype, r.messagetype) AS messagetype, "
        "COALESCE(l.messagesource, r.messagesource) AS messagesource, "
        "COALESCE(l.messagetext, r.messagetext) AS messagetext, l.n AS duckdb_rows, r.n AS candidate_rows "
        f"FROM ({groups.format(reference / 'DImessages.parquet')}) l "
        f"FULL JOIN ({groups.format(other / 'DImessages.parquet')}) r ON {on} "
        "WHERE l.n IS NULL OR r.n IS NULL ORDER BY ALL"
    )
    return [dict(zip(result.columns, row, strict=True)) for row in result.fetchall()]


def audit_matrix(platform: str, reference: Path, out: Path) -> dict[str, object]:
    from benchbox.core.tpcdi.platform_profile import profile_for

    modifications = [name for name in profile_for(platform).appendix_modifications if name != "alias_derived_tables"]
    command = [sys.executable, str(SCRIPTS / "compare_warehouses.py"), str(reference), "--audit-only"]
    command += ["--broken-matrix", "--audit-modifications", ",".join(modifications)]
    done = shell([*command, "--json", str(out / "matrix.json")])
    return {
        "modifications": modifications,
        "exit": done.returncode,
        "output": (done.stdout + done.stderr).splitlines()[-30:],
    }


def versions() -> dict[str, str]:
    found = {}
    for package in ("pymysql", "duckdb", "sqlglot"):
        try:
            found[package] = metadata.version(package)
        except metadata.PackageNotFoundError:
            continue
    pin = json.loads((ROOT / "benchbox" / "_vendor" / "sqlglot.json").read_text(encoding="utf-8"))
    found["benchbox-sqlglot"] = f"{pin['version']} {pin['fork_sha']}"
    return found


def probe_sf3(platform: str, out: Path) -> None:
    service, variants = ENGINES[platform]
    options = variants[0][1]
    out.mkdir(parents=True, exist_ok=True)
    report: dict[str, object] = {
        "platform": platform,
        "commit": shell(["git", "rev-parse", "HEAD"], cwd=ROOT).stdout.strip(),
        "versions": versions(),
        "host": shell(["sh", "-c", "nproc; free -b; df -h ."]).stdout.splitlines(),
    }
    up = compose(service, "up", "-d", "--wait", "--wait-timeout", "600")
    report["compose_exit"] = up.returncode
    if up.returncode:
        report["compose_error"] = up.stderr.splitlines()[-30:]
    else:
        stop = threading.Event()
        memory: dict[str, int] = {}
        sampler = threading.Thread(
            target=sample_container_memory, args=(service, stop, memory, out / "memory.log"), daemon=True
        )
        sampler.start()
        since = int(time.time())
        os.environ[PROBE_ENV] = "1"
        report["cell"] = run_cell(
            out / "sf3",
            platform,
            options,
            candidate=True,
            scale="3",
            timeout=PROBE_CELL_TIMEOUT_SECONDS,
        )
        stop.set()
        sampler.join()
        report["sampled_memory"] = memory
        report["failure"] = failure_evidence(service, since, out / "sf3")
    report["containers"] = container_evidence(service)
    logs = compose(service, "logs", "--no-color", "--tail", "5000").stdout
    (out / "server.log").write_text(logs, encoding="utf-8")
    compose(service, "down", "-v")
    (out / "report.json").write_text(json.dumps(report, indent=1, default=str) + "\n", encoding="utf-8")


def run(platform: str, out: Path) -> None:
    service, variants = ENGINES[platform]
    out.mkdir(parents=True, exist_ok=True)
    report: dict[str, object] = {
        "platform": platform,
        "commit": shell(["git", "rev-parse", "HEAD"], cwd=ROOT).stdout.strip(),
        "versions": versions(),
        "strict_render": strict_render(platform),
    }
    reference = run_cell(out / "duckdb", "duckdb", ("allow_third_party_extensions=true",), candidate=False)
    report["reference"] = {key: reference[key] for key in ("exit", "wall_seconds", "exported")}
    if not reference["exported"]:
        report["reference"] = reference
    else:
        report["audit_matrix"] = audit_matrix(platform, out / "duckdb" / "export", out)
    report["variants"] = {}
    for variant, options in variants:
        entry: dict[str, object] = {"options": options}
        report["variants"][variant] = entry
        for attempt in range(3):
            up = compose(service, "up", "-d", "--wait", "--wait-timeout", "600")
            if not up.returncode:
                break
            time.sleep(120 * (attempt + 1))
        entry["compose_exit"] = up.returncode
        if up.returncode:
            entry["compose_error"] = up.stderr.splitlines()[-30:]
            entry["server_log"] = compose(service, "logs", "--tail", "80").stdout.splitlines()
            entry["containers"] = container_evidence(service)
            compose(service, "down", "-v")
            continue
        stop = threading.Event()
        memory: dict[str, int] = {}
        sampler = threading.Thread(target=sample_container_memory, args=(service, stop, memory), daemon=True)
        sampler.start()
        since = int(time.time())
        entry["cell"] = run_cell(out / variant, platform, options, candidate=True, keep_going=variant == "keep_going")
        stop.set()
        sampler.join()
        entry["sampled_memory"] = memory
        entry["failure"] = failure_evidence(service, since, out / variant)
        entry["containers"] = container_evidence(service)
        logs = compose(service, "logs", "--no-color").stdout
        (out / variant / "server.log").write_text(logs, encoding="utf-8")
        compose(service, "down", "-v")
        if reference["exported"] and entry["cell"]["exported"]:
            entry["compare"] = compare(out / "duckdb" / "export", out / variant / "export", out / variant)
    report["quality_changes"] = shell(["git", "status", "--porcelain", "quality"], cwd=ROOT).stdout.splitlines()
    (out / "report.json").write_text(json.dumps(report, indent=1, default=str) + "\n", encoding="utf-8")
    print("DISCOVERY-REPORT-BEGIN")
    print(json.dumps(report, indent=1, default=str))
    print("DISCOVERY-REPORT-END")


if __name__ == "__main__":
    if sys.argv[1] == "cell":
        cell(sys.argv[2:])
    elif sys.argv[1] == "probe":
        probe_sf3(sys.argv[2], Path(sys.argv[3]).resolve())
    else:
        run(sys.argv[2], Path(sys.argv[3]).resolve())
