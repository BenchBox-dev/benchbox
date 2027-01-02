import json
import os
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

import psycopg

PLATFORM = os.environ["PROBE_PLATFORM"]
RELEASES = os.environ["PROBE_RELEASES"].split(",")
MODE = os.environ["PROBE_MODE"]
PASSWORD = "Benchbox1!" if PLATFORM == "cedardb" else "benchbox"
LOCAL = PLATFORM in ("duckdb", "sqlite", "gizmosql")
ROOT = Path(tempfile.mkdtemp())
DATAGEN = ROOT / "datagen"

FK_ON = "primary_keys: {enabled: true}\nforeign_keys: {enabled: true}\n"
FK_OFF = "primary_keys: {enabled: true}\nforeign_keys: {enabled: false}\n"
(ROOT / "fk_on.yaml").write_text(FK_ON)
(ROOT / "fk_off.yaml").write_text(FK_OFF)


def say(text):
    print(f"PROBE {text}", flush=True)


def connect(database):
    return psycopg.connect(
        host="localhost", port=5432, user="benchbox", password=PASSWORD, dbname=database, autocommit=True
    )


def admin_database():
    return "benchbox_test"


def state(database):
    with connect(database) as connection:
        tables = connection.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public'").fetchall()
        rows = {}
        for (table,) in sorted(tables):
            if not table.startswith("benchbox_"):
                rows[table] = connection.execute(f'SELECT count(*) FROM public."{table}"').fetchone()[0]
        try:
            keys = connection.execute(
                "SELECT count(*) FROM pg_constraint c JOIN pg_namespace n ON n.oid = c.connamespace "
                "WHERE c.contype = 'f' AND n.nspname = 'public'"
            ).fetchone()[0]
        except Exception as error:
            keys = f"unreadable: {error}"
    return rows, keys


def result_summary(results):
    found = [p for p in sorted(results.rglob("*.json")) if ".plans." not in p.name and ".tuning." not in p.name]
    for path in found:
        document = json.loads(path.read_text())
        if not isinstance(document, dict) or "queries" not in document:
            continue
        statuses = {}
        for query in document.get("queries", []):
            key = str(query.get("status"))
            statuses[key] = statuses.get(key, 0) + 1
        returned = {q.get("id"): q.get("rows") for q in document.get("queries", []) if q.get("id") in ("1", "Q1", "5")}
        say(f"    result file {path.name}: keys={sorted(document)}")
        say(f"    summary={json.dumps(document.get('summary'))[:900]}")
        say(f"    query statuses={statuses} sample rows={returned}")
        for key in ("phases", "tables", "validation", "export"):
            if key in document:
                say(f"    {key}={json.dumps(document[key])[:900]}")
        return path
    say(f"    no result file with queries; json files: {[p.name for p in found]}")
    return None


def cli(release, output):
    if release == "dev":
        return [os.environ["GITHUB_WORKSPACE"] + "/.venv/bin/benchbox"]
    extra = "gizmosql,duckdb" if PLATFORM == "gizmosql" else "duckdb" if LOCAL else "postgresql,duckdb"
    return ["uvx", "--from", f"benchbox[{extra}]=={release}", "benchbox"]


def start_gizmosql(work, command):
    import gizmosql

    log = (work / "server.log").open("wb")
    server = gizmosql.Server(
        username="benchbox",
        password=PASSWORD,
        version="1.42.5",
        database_filename=work / "server.duckdb",
        startup_timeout=120,
        stdout=log,
        stderr=log,
    )
    server.start()
    options = {"host": server.host, "port": server.port, "username": "benchbox", "password": PASSWORD}
    options.update({"tls": "false", "allow_insecure_connection": "true"})
    for name, value in options.items():
        command += ["--platform-option", f"{name}={value}"]
    return server


def report(code, output):
    wanted = (
        "❌",
        "✅ Data loading",
        "violates",
        "SUCCESS",
        "FAILED",
        "Failed to load",
        "Error",
        "Queries",
        "total rows",
    )
    lines = [line for line in output.splitlines() if any(word in line for word in wanted)]
    for line in lines[:14] + (["..."] + lines[-8:] if len(lines) > 22 else lines[14:22]):
        say(f"    | {line.strip()[:220]}")
    if code != 0:
        for line in output.splitlines()[-8:]:
            say(f"    tail| {line.strip()[:220]}")


def run(release, label, benchmark, scale, phases, tuning, submit=False, database=None, keep=False):
    reused = database is not None
    database = database or f"probe_{uuid.uuid4().hex[:8]}"
    work = ROOT / f"{database}_{uuid.uuid4().hex[:4]}"
    results = work / "results"
    work.mkdir()
    command = cli(release, work) + ["run", "--platform", PLATFORM, "--benchmark", benchmark, "--scale", scale]
    command += ["--phases", phases, "--non-interactive", "--output", str(DATAGEN / f"{benchmark}_{release}")]
    if tuning:
        command += ["--tuning", str(ROOT / tuning) if tuning.endswith(".yaml") else tuning]
    server = start_gizmosql(work, command) if PLATFORM == "gizmosql" else None
    if not LOCAL:
        if not reused:
            with connect(admin_database()) as admin:
                admin.execute(f'CREATE DATABASE "{database}"')
        options = {
            "host": "localhost",
            "port": 5432,
            "username": "benchbox",
            "password": PASSWORD,
            "database": database,
        }
        for name, value in options.items():
            command += ["--platform-option", f"{name}={value}"]
    environment = {**os.environ, "BENCHBOX_RESULTS_DIR": str(results)}
    started = time.monotonic()
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=20000, env=environment, cwd=work)
        code, output = done.returncode, done.stdout + done.stderr
    except subprocess.TimeoutExpired:
        code, output = "timeout", ""
    finally:
        if server:
            server.stop()
    say(
        f"== {PLATFORM} {release} {benchmark} sf={scale} phases={phases} tuning={label}: exit={code} ({time.monotonic() - started:.0f}s)"
    )
    report(code, output)
    if not LOCAL:
        try:
            rows, keys = state(database)
            empty = [name for name, count in rows.items() if not count]
            say(f"    foreign key constraints={keys} empty tables={len(empty)}/{len(rows)} rows={rows}")
        except Exception as error:
            say(f"    could not read the database: {error}")
        try:
            if keep:
                raise RuntimeError("kept for the next run")
            with connect(admin_database()) as admin:
                admin.execute(f'DROP DATABASE IF EXISTS "{database}"')
        except Exception as error:
            say(f"    drop skipped: {error}")
    if "power" in phases or "load" in phases:
        for failed in sorted(results.rglob("*.failed.json")):
            done = subprocess.run(
                cli(release, work) + ["submit", str(failed), "--output", str(work / "failed_bundle")],
                capture_output=True,
                text=True,
                timeout=600,
                env=environment,
                cwd=work,
            )
            say(
                f"    submit of the failed result: exit={done.returncode} {(done.stdout + done.stderr).strip()[-200:]!r}"
            )
    if "power" in phases:
        path = result_summary(results)
        if path and submit:
            bundle = work / "bundle"
            done = subprocess.run(
                cli(release, work) + ["submit", str(path), "--output", str(bundle)],
                capture_output=True,
                text=True,
                timeout=600,
                env=environment,
                cwd=work,
            )
            say(
                f"    benchbox submit --output: exit={done.returncode} files={sorted(p.name for p in bundle.rglob('*') if p.is_file())}"
            )
            for line in (done.stdout + done.stderr).splitlines()[-14:]:
                say(f"    submit| {line.strip()[:220]}")


def split(release):
    benchmark = os.environ.get("PROBE_BENCHMARKS") or "tpch"
    scale = "1" if benchmark == "tpcds" else "0.01"
    for tuning in ("tuned", "fk_on.yaml"):
        database = f"probe_{uuid.uuid4().hex[:8]}"
        with connect(admin_database()) as admin:
            admin.execute(f'CREATE DATABASE "{database}"')
        run(release, f"{tuning} load only", benchmark, scale, "generate,load", tuning, database=database, keep=True)
        run(
            release,
            f"{tuning} power on that database",
            benchmark,
            scale,
            "power",
            tuning,
            submit=True,
            database=database,
        )


def main():
    for release in RELEASES:
        if MODE == "complete":
            for name in os.environ["PROBE_BENCHMARKS"].split(","):
                scale = "1" if name in ("metadata_primitives", "tpcds") else "0.01"
                for label, tuning in (("fk-on yaml", "fk_on.yaml"), ("tuned", "tuned")):
                    run(release, label, name, scale, "generate,load,power", tuning, submit=True)
        elif MODE == "workaround":
            phases = os.environ["PROBE_BENCHMARKS"]
            run(release, "fk-off yaml", "tpcds", "1", phases, "fk_off.yaml", submit=True)
        elif MODE == "split":
            split(release)
        elif MODE == "tpch":
            run(release, "tuned", "tpch", "0.01", "generate,load,power", "tuned", submit=True)
            run(release, "notuning", "tpch", "0.01", "generate,load,power", "notuning")
            run(release, "fk-on yaml", "tpch", "0.01", "generate,load,power", "fk_on.yaml", submit=True)
            run(release, "fk-off yaml", "tpch", "0.01", "generate,load,power", "fk_off.yaml")
            run(release, "(no flag)", "tpch", "0.01", "generate,load", None)
        else:
            names = os.environ["PROBE_BENCHMARKS"].split(",")
            for name in names:
                scale = "1" if name.startswith("tpcds") or name in ("tpcdi", "metadata_primitives") else "0.01"
                run(release, "fk-on yaml", name, scale, "generate,load", "fk_on.yaml")


main()
