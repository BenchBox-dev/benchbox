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
PG_FAMILY = ("citus", "timescaledb", "paradedb", "pg-duckdb", "pg-mooncake")
USER_RELATIONS = (
    "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace LEFT JOIN pg_am a ON a.oid = c.relam "
    "WHERE n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast') "
)
CATALOG_QUERIES: dict[str, str] = {
    "extensions": "SELECT extname, extversion FROM pg_extension ORDER BY 1",
    "preload": "SELECT current_setting('shared_preload_libraries')",
    "access_methods": "SELECT n.nspname, c.relkind::text, a.amname, count(*) "
    + USER_RELATIONS
    + "GROUP BY 1, 2, 3 ORDER BY 1, 2, 3",
    "extension_settings": "SELECT name, setting, source FROM pg_settings WHERE name ~ "
    "'^(duckdb|citus|timescaledb|paradedb|pg_search|mooncake)[.]' AND (source <> 'default' "
    "OR name IN ('duckdb.force_execution', 'timescaledb.restoring')) ORDER BY 1",
}
ENGINE_CATALOG_QUERIES: dict[str, dict[str, str]] = {
    "citus": {"distributed_tables": "SELECT count(*) FROM pg_dist_partition"},
    "timescaledb": {
        "hypertables": "SELECT count(*) FROM timescaledb_information.hypertables",
        "chunks": "SELECT count(*) FROM timescaledb_information.chunks",
    },
    "paradedb": {
        "bm25_indexes": "SELECT count(*) FROM pg_indexes WHERE indexdef ILIKE '%USING bm25%'",
    },
    "pg-duckdb": {"force_execution": "SHOW duckdb.force_execution"},
    "pg-mooncake": {"mooncake_tables": "SELECT count(*) FROM mooncake.list_tables()"},
}
PLANNED_STATEMENT = re.compile(
    r"\A(?:\s|--[^\n]*\n|/\*.*?\*/)*(?:INSERT|UPDATE|DELETE|WITH|SELECT|CREATE\s+(?:TEMP\w*\s+)?TABLE\s+\S+\s+AS)\b",
    re.I | re.S,
)

PG = "benchbox.platforms.postgresql_tpcdi:PostgreSQLTPCDIHooks"
DUCK = "benchbox.platforms.duckdb_tpcdi:DuckDBTPCDIHooks"
ADBC = "discovery_hooks:AdbcDuckDBHooks"
GENERIC = "discovery_hooks:PostgresProfileHooks"
BACKTICK = "discovery_hooks:PostgresProfileBacktickHooks"
CLICKHOUSE = "benchbox.platforms.clickhouse_local_tpcdi:ClickHouseLocalTPCDIHooks"
PYSPARK = "benchbox.platforms.pyspark_tpcdi:PySparkTPCDIHooks"
CANDIDATES: dict[str, tuple[str, str, str]] = {
    "sqlite": ("benchbox.platforms.sqlite:SQLiteAdapter", "postgresql", GENERIC),
    "ducklake": ("benchbox.platforms.ducklake:DuckLakeAdapter", "duckdb", DUCK),
    "gizmosql": ("benchbox.platforms.gizmosql:GizmoSQLAdapter", "duckdb", ADBC),
    "hardcharger": ("benchbox.platforms.hardcharger:HardchargerAdapter", "duckdb", ADBC),
    "clickhouse": ("benchbox.platforms.clickhouse.adapter:ClickHouseAdapter", "clickhouse-local", CLICKHOUSE),
    "clickhouse-server": (
        "benchbox.platforms.clickhouse_server:ClickHouseServerAdapter",
        "clickhouse-local",
        "discovery_hooks:ClickHouseServerHooks",
    ),
    "timescaledb": ("benchbox.platforms.timescaledb:TimescaleDBAdapter", "postgresql", PG),
    "pg-mooncake": ("benchbox.platforms.pg_mooncake:PgMooncakeAdapter", "postgresql", PG),
    "pg-duckdb": ("benchbox.platforms.pg_duckdb:PgDuckDBAdapter", "postgresql", PG),
    "paradedb": ("benchbox.platforms.paradedb:ParadeDBAdapter", "postgresql", PG),
    "citus": ("benchbox.platforms.citus:CitusAdapter", "postgresql", PG),
    "firebolt": ("benchbox.platforms.firebolt:FireboltAdapter", "postgresql", GENERIC),
    "influxdb": (
        "benchbox.platforms.influxdb.adapter:InfluxDBAdapter",
        "datafusion",
        "benchbox.platforms.datafusion_tpcdi:DataFusionTPCDIHooks",
    ),
    "spark": ("benchbox.platforms.spark:SparkAdapter", "pyspark", PYSPARK),
    "velox": ("benchbox.platforms.velox:VeloxAdapter", "pyspark", PYSPARK),
    "singlestore": ("benchbox.platforms.singlestore:SingleStoreAdapter", "postgresql", BACKTICK),
    "questdb": ("benchbox.platforms.questdb:QuestDBAdapter", "postgresql", GENERIC),
    "databend": ("benchbox.platforms.databend.adapter:DatabendAdapter", "postgresql", BACKTICK),
}
PG_OPTIONS = ("username=benchbox", "password=benchbox", "database=benchbox_test")
OPTIONS: dict[str, tuple[str, ...]] = {
    "sqlite": (),
    "ducklake": ("allow_third_party_extensions=true",),
    "gizmosql": (),
    "hardcharger": (),
    "clickhouse": (),
    "clickhouse-server": ("password=benchbox",),
    "timescaledb": PG_OPTIONS,
    "pg-mooncake": PG_OPTIONS,
    "pg-duckdb": PG_OPTIONS,
    "paradedb": PG_OPTIONS,
    "citus": PG_OPTIONS,
    "firebolt": ("url=http://localhost:3473",),
    "influxdb": ("host=localhost", "port=8181", "ssl=false"),
    "spark": (),
    "velox": ("endpoint=sc://localhost:50051", "gluten_jar_path=/opt/gluten.jar"),
    "singlestore": ("port=13306", "username=root", "password=benchbox"),
    "questdb": (),
    "databend": ("host=localhost", "port=8000", "username=benchbox", "password=benchbox", "ssl=false"),
}
FEATURE_PROBES = (
    "CREATE TABLE tpcdi_probe_a AS SELECT 1 AS x",
    "CREATE OR REPLACE TABLE tpcdi_probe_a AS SELECT 2 AS x",
    "CREATE TABLE tpcdi_probe_b AS SELECT * FROM tpcdi_probe_a",
    "ALTER TABLE tpcdi_probe_b RENAME TO tpcdi_probe_c",
    "UPDATE tpcdi_probe_a SET x = 3 WHERE x IN (SELECT x FROM tpcdi_probe_a)",
    "DELETE FROM tpcdi_probe_a WHERE x = 3",
    "INSERT INTO tpcdi_probe_a SELECT row_number() OVER (ORDER BY x) FROM tpcdi_probe_a",
    "MERGE INTO tpcdi_probe_a AS t USING tpcdi_probe_c AS s ON t.x = s.x WHEN NOT MATCHED THEN INSERT (x) VALUES (s.x)",
    "BEGIN",
    "INSERT INTO tpcdi_probe_a SELECT 9",
    "ROLLBACK",
    "DROP TABLE IF EXISTS tpcdi_probe_a",
    "DROP TABLE IF EXISTS tpcdi_probe_c",
)


def resolve(path: str) -> type:
    module, _, name = path.partition(":")
    sys.path.insert(0, str(SCRIPTS))
    return getattr(importlib.import_module(module), name)


def install_candidate(platform: str) -> type:
    from benchbox.core.tpcdi import run_gate

    adapter_path, lead, hooks_path = CANDIDATES[platform]
    adapter, hooks = resolve(adapter_path), resolve(hooks_path)
    if lead == "duckdb":
        adapter.allow_third_party_extensions = True
    real = run_gate.profile_for
    run_gate.profile_for = lambda key: real(lead if key == platform else key)
    os.environ["BENCHBOX_TPCDI_CANDIDATE"] = lead
    if hooks_path == "benchbox.platforms.datafusion_tpcdi:DataFusionTPCDIHooks":
        adapter.tpcdi_hooks = lambda self: hooks()
    else:
        adapter.tpcdi_hooks = lambda self: hooks(self)
    return hooks


def first_lines(value: object, limit: int = 1500) -> str:
    return str(value)[:limit]


def emit(record: dict[str, object]) -> None:
    with Path(os.environ[EVIDENCE_ENV]).open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, default=str) + "\n")


def explain(hooks: object, connection: object, sql: str, parameters: object) -> list[str]:
    if os.environ.get("BENCHBOX_TPCDI_DISCOVERY_PLATFORM") not in PG_FAMILY or not PLANNED_STATEMENT.match(sql):
        return []
    from benchbox.core.tpcdi.database_hooks import unwrap

    raw = unwrap(connection)
    nested = raw.info.transaction_status.name == "INTRANS"
    if nested:
        raw.execute("SAVEPOINT tpcdi_explain")
    try:
        statement = f"EXPLAIN {sql}"
        cursor = raw.execute(statement, dict(parameters)) if parameters else raw.execute(statement)
        plan = [str(row[0]) for row in cursor.fetchall()]
    except Exception as error:
        plan = [f"EXPLAIN failed: {first_lines(error, 400)}"]
    if nested:
        raw.execute("ROLLBACK TO SAVEPOINT tpcdi_explain")
    elif raw.info.transaction_status.name == "INERROR":
        raw.rollback()
    return plan


def statement_timed_out(platform: str, number: int, sql: str, plan: list[str]) -> None:
    emit(
        {
            "kind": "statement_timeout",
            "number": number,
            "seconds": STATEMENT_TIMEOUT_SECONDS,
            "statement": sql[:4000],
            "plan": plan,
            "server_activity": server_activity(platform),
            "container_cpu": shell(["docker", "stats", "--no-stream", "--format", "{{.Name}} {{.CPUPerc}}"]).stdout,
        }
    )
    os._exit(124)


def summarize(plans: dict, plan: list[str]) -> None:
    if not plan:
        return
    if plan[0].startswith("EXPLAIN failed"):
        plans["failed"].append(plan[0])
        return
    plans["explained"] += 1
    for line in plan:
        found = re.search(r"((?:Custom|Foreign) Scan(?: \([^)]*\))?|DuckDB[A-Za-z]+)", line)
        if found:
            plans["nodes"][found[1]] = plans["nodes"].get(found[1], 0) + 1


def emit_catalogs(platform: str | None, connection: object, plans: dict) -> None:
    from benchbox.core.tpcdi.database_hooks import unwrap

    if platform not in PG_FAMILY:
        return
    raw = unwrap(connection)
    deferred = plans.pop("deferred")
    if deferred:
        explain_after_run(raw, deferred, plans)
    for name, query in (CATALOG_QUERIES | ENGINE_CATALOG_QUERIES[platform]).items():
        try:
            emit({"kind": "catalog", "name": name, "rows": raw.execute(query).fetchall()})
        except Exception as error:
            emit({"kind": "catalog", "name": name, "error": first_lines(error, 300)})
    emit({"kind": "plans", **plans, "failed": plans["failed"][:5], "failed_count": len(plans["failed"])})


def explain_after_run(raw: object, statements: list, plans: dict) -> None:
    import psycopg

    info = raw.info
    with psycopg.connect(
        host=info.host, port=info.port, dbname=info.dbname, user=info.user, password="benchbox", autocommit=True
    ) as separate:
        for sql, parameters in statements:
            try:
                statement = f"EXPLAIN {sql}"
                cursor = separate.execute(statement, parameters) if parameters else separate.execute(statement)
                plan = [str(row[0]) for row in cursor.fetchall()]
            except Exception as error:
                plan = [f"EXPLAIN failed: {first_lines(error, 400)}"]
            summarize(plans, plan)


def record_network_peers() -> None:
    seen: set[str] = set()

    def hook(event: str, args: tuple) -> None:
        if event == "socket.getaddrinfo":
            peer = str(args[0])
        elif event == "socket.connect":
            peer = str(args[1][0] if isinstance(args[1], tuple) else args[1])
        else:
            return
        if peer not in seen:
            seen.add(peer)
            emit({"kind": "network_peer", "peer": peer})

    sys.addaudithook(hook)


def cell(argv: list[str]) -> None:
    from benchbox.core.tpcdi import benchmark as tpcdi_benchmark
    from benchbox.core.tpcdi.database_hooks import DatabaseAPIHooks
    from benchbox.core.tpcdi.export import export_warehouse

    platform = os.environ.get("BENCHBOX_TPCDI_DISCOVERY_PLATFORM")
    hooks_class = install_candidate(platform) if platform else DatabaseAPIHooks
    execute = hooks_class.execute
    load_files = hooks_class.load_files
    run_audit = tpcdi_benchmark.run_audit
    state = {"probed": False, "count": 0}
    plans = {"explained": 0, "failed": [], "nodes": {}, "deferred": []}
    record_network_peers()

    def probe(hooks: object, connection: object) -> None:
        for statement in FEATURE_PROBES if platform else ():
            try:
                result = execute(hooks, connection, statement)
                fetch = getattr(result, "fetchall", None)
                if fetch:
                    try:
                        fetch()
                    except Exception as error:
                        if "produce records" not in str(error):
                            raise
                emit({"kind": "probe", "statement": statement, "ok": True})
            except Exception as error:
                emit({"kind": "probe", "statement": statement, "ok": False, "error": first_lines(error, 500)})

    def observed_execute(self, connection, sql, parameters=None):
        if not state["probed"]:
            state["probed"] = True
            probe(self, connection)
        state["count"] += 1
        number = state["count"]
        inflight = Path(os.environ[EVIDENCE_ENV]).with_name(f"inflight-{threading.get_ident()}.json")
        inflight.write_text(
            json.dumps({"number": number, "started": time.time(), "statement": sql[:4000]}), encoding="utf-8"
        )
        if platform == "pg-duckdb":
            if PLANNED_STATEMENT.match(sql):
                plans["deferred"].append((sql, dict(parameters) if parameters else None))
            plan = []
        else:
            plan = explain(self, connection, sql, parameters)
        summarize(plans, plan)
        watchdog = threading.Timer(STATEMENT_TIMEOUT_SECONDS, statement_timed_out, (self.platform, number, sql, plan))
        watchdog.daemon = True
        watchdog.start()
        started = time.monotonic()
        try:
            result = execute(self, connection, sql, parameters)
            elapsed = time.monotonic() - started
            if elapsed > 20:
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
            raise
        finally:
            watchdog.cancel()

    def observed_load(self, connection, relation, spec, paths):
        try:
            return load_files(self, connection, relation, spec, paths)
        except Exception as error:
            emit({"kind": "ingest_error", "relation": relation, "error": first_lines(error)})
            raise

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
        emit_catalogs(platform, connection, plans)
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

    hooks_class.execute = observed_execute
    hooks_class.load_files = observed_load
    tpcdi_benchmark.run_audit = observed_audit

    from benchbox.cli.app import main

    sys.argv = ["benchbox", *argv]
    main()


def shell(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, capture_output=True, text=True, errors="replace", **kwargs)


def strict_render(platform: str) -> dict[str, object]:
    path = ROOT / "tests" / "unit" / "core" / "tpcdi" / "test_sql_candidate_profiles.py"
    spec = importlib.util.spec_from_file_location("candidate_profiles", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(ROOT))
    spec.loader.exec_module(module)
    units, failures = module.rendered(platform)
    return {"units": len(units), "failures": failures}


def sample_java_rss(stop: threading.Event, peak: list[int]) -> None:
    while not stop.wait(2):
        total = 0
        for line in shell(["ps", "-eo", "rss=,comm="]).stdout.splitlines():
            fields = line.split()
            if len(fields) == 2 and fields[1] == "java":
                total += int(fields[0])
        peak[0] = max(peak[0], total)


def compose(service: str, *args: str) -> subprocess.CompletedProcess[str]:
    return shell(["docker", "compose", "-f", str(ROOT / "docker" / service / "docker-compose.yml"), *args])


def sample_container_memory(service: str, stop: threading.Event, seen: dict[str, int]) -> None:
    while not stop.wait(3):
        for identifier in compose(service, "ps", "-q").stdout.split():
            shown = shell(["docker", "exec", identifier, "cat", "/sys/fs/cgroup/memory.current"])
            if shown.returncode == 0:
                seen["max_current_bytes"] = max(seen.get("max_current_bytes", 0), int(shown.stdout))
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


def server_activity(platform: str) -> list[str]:
    if platform not in ("postgresql", "cedardb"):
        return []
    query = (
        "SELECT pid, state, wait_event_type, wait_event, now() - query_start, left(query, 1500) "
        "FROM pg_stat_activity WHERE state <> 'idle' AND pid <> pg_backend_pid()"
    )
    database = "benchbox_test"
    shown = compose(platform, "exec", "-T", platform, "psql", "-U", "benchbox", "-d", database, "-At", "-c", query)
    return (shown.stdout + shown.stderr).splitlines()[-60:]


def run_cell(out: Path, platform: str, options: tuple[str, ...], candidate: bool) -> dict[str, object]:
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
    if candidate:
        environment["BENCHBOX_TPCDI_DISCOVERY_PLATFORM"] = platform
    command = [sys.executable, str(Path(__file__).resolve()), "cell", "run", "--platform", platform]
    command += [
        "--mode",
        "sql",
        "--benchmark",
        "tpcdi",
        "--scale",
        "0.01",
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
        activity: list[str] = []
        try:
            status: int | str = process.wait(timeout=CELL_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            activity = server_activity(platform)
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
        "server_activity": activity,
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
    }


def versions() -> dict[str, str]:
    found = {}
    for package in ("psycopg", "pymysql", "trino", "presto-python-client", "pyspark", "grpcio", "duckdb", "sqlglot"):
        try:
            found[package] = metadata.version(package)
        except metadata.PackageNotFoundError:
            continue
    return found


def local_server(platform: str, out: Path) -> tuple[object, tuple[str, ...]]:
    if platform not in ("gizmosql", "hardcharger"):
        return None, ()
    log = (out / "server.log").open("wb")
    if platform == "gizmosql":
        import gizmosql

        server = gizmosql.Server(
            username="benchbox", password="benchbox-tpcdi", startup_timeout=120, stdout=log, stderr=log
        )
    else:
        import hardcharger

        server = hardcharger.Server()
    server.start()
    options = [f"host={server.host}", f"port={server.port}", "tls=false", "allow_insecure_connection=true"]
    options += [
        f"username={getattr(server, 'username', 'benchbox')}",
        f"password={getattr(server, 'password', 'benchbox-tpcdi')}",
    ]
    return server, tuple(options)


def run(platform: str, out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    report: dict[str, object] = {
        "platform": platform,
        "lead": CANDIDATES[platform][1],
        "commit": shell(["git", "rev-parse", "HEAD"], cwd=ROOT).stdout.strip(),
        "versions": versions(),
    }
    reference = run_cell(out / "duckdb", "duckdb", ("allow_third_party_extensions=true",), candidate=False)
    report["reference"] = {key: reference[key] for key in ("exit", "wall_seconds", "exported")}
    if not reference["exported"]:
        report["reference"] = reference
    server = None
    try:
        server, server_options = local_server(platform, out)
    except Exception as error:
        report["server_error"] = first_lines(error)
        server_options = None
    if server_options is not None:
        entry: dict[str, object] = {"options": OPTIONS[platform]}
        report["cell"] = entry
        cell_result = run_cell(out / "candidate", platform, (*OPTIONS[platform], *server_options), candidate=True)
        entry.update(cell_result)
        if reference["exported"] and cell_result["exported"]:
            report["compare"] = compare(out / "duckdb" / "export", out / "candidate" / "export", out / "candidate")
    if server is not None:
        server.stop()
    (out / "report.json").write_text(json.dumps(report, indent=1, default=str) + "\n", encoding="utf-8")
    print("DISCOVERY-REPORT-BEGIN")
    print(json.dumps(report, indent=1, default=str))
    print("DISCOVERY-REPORT-END")


if __name__ == "__main__":
    if sys.argv[1] == "cell":
        cell(sys.argv[2:])
    else:
        run(sys.argv[2], Path(sys.argv[3]).resolve())
