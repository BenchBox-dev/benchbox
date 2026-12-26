import os, subprocess, sys
from benchbox.platforms import get_platform_adapter

platform, raw = sys.argv[1], sys.argv[2]
options = dict(pair.split("=", 1) for pair in raw.split(",") if "=" in pair)
named_by_benchbox = platform in ("trino", "presto", "clickhouse-server", "pyspark")
if not named_by_benchbox:
    options["database"] = "marker_check"
typed = {k: int(v) if v.isdigit() else {"true": True, "false": False}.get(v, v) for k, v in options.items()}
bad = 0

def report(step, ok, detail=""):
    global bad
    bad += not ok
    print(f"MARKER {platform} | {step} | {'ok' if ok else 'BAD'} {detail}", flush=True)

def run(*extra):
    cmd = ["uv", "run", "--no-sync", "benchbox", "run", "--platform", platform, "--benchmark", "tpch", "--scale", "0.01",
           "--phases", "generate,load", "--non-interactive", *extra]
    for k, v in options.items():
        cmd += ["--platform-option", f"{k}={v}"]
    r = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=1200)
    return r.returncode, r.stdout + r.stderr

def with_connection(action):
    config = {"benchmark": "tpch", "scale_factor": 0.01, **typed} if named_by_benchbox else typed
    adapter = get_platform_adapter(platform, **config)
    adapter.skip_database_management = True
    print("using", getattr(adapter, "schema", None), getattr(adapter, "database", None), flush=True)
    connection = adapter.create_connection(**({} if named_by_benchbox else {"database": "marker_check"}))
    try:
        return action(adapter, connection)
    finally:
        adapter.close_connection(connection)

def tables():
    return with_connection(lambda a, c: sorted(t.lower() for t in a._get_existing_tables(c)))

def drop(*names):
    def go(a, c):
        for n in names:
            print(n, a.execute_query(c, f"DROP TABLE {n}", "probe").get("status"))
        if callable(getattr(c, "commit", None)):
            c.commit()
    with_connection(go)

code, out = run()
report("first load", code == 0, "" if code == 0 else out[-2500:])
if "Could not mark" in out:
    report("marker written", False, out[out.index("Could not mark") - 1500:][:2500])
found = tables()
report("marker listed", "benchbox_tuning_metadata" in found, str(found))
code, out = run()
report("complete database reused", code == 0 and "Dropped database" not in out, "" if code == 0 else out[-2000:])
drop("lineitem")
code, out = run()
report("incomplete marked database rebuilt", code == 0 and "lineitem" in tables(), "" if code == 0 else out[-2500:])
drop("lineitem", "benchbox_tuning_metadata")
before = tables()
code, out = run()
flat = " ".join(out.split())
report("unmarked incomplete database refused", code != 0 and "no BenchBox marker" in flat, f"exit {code} " + flat[-900:])
report("unmarked tables kept", tables() == before and "orders" in before, str(before))
sys.exit(bool(bad))
