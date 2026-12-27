import datetime as dt
import random
import subprocess
import sys
import time
from collections import Counter

PROBE = """
import importlib
import sys
from pathlib import Path
from benchbox.core.tpcdi.etl.render import render_sql
engine = sys.argv[1]
profile = importlib.import_module("benchbox.sql_compat.rules.query_adapter." + engine + "_tpcdi_rewrites").TPCDI_PROFILE
text = Path("benchbox/core/tpcdi/etl/historical/fact_market_history.sql").read_text(encoding="utf-8")
query = text[text.index("WITH market AS ("):text.index("),\\npriced AS (")] + ") SELECT * FROM market"
print(render_sql(query, profile)[0])
"""

FORMS = {
    "A": "today: range_windows_to_self_join",
    "Y": "year_range_frames_to_numeric_key",
    "BY": "year_range_frames_to_numeric_key with date decode",
    "B": "native calendar RANGE with date decode",
    "C": "month blocks",
}

TABLE = """CREATE TABLE {name} (dm_date DATE, dm_s_symb VARCHAR(16), dm_close DECIMAL(8,2), dm_high DECIMAL(8,2),
  dm_low DECIMAL(8,2), dm_vol BIGINT, batchid INT) DISTRIBUTED BY HASH(dm_s_symb) BUCKETS 8
  PROPERTIES ("replication_num" = "1");
"""


def restore():
    subprocess.run(["git", "checkout", "-q", "--", "benchbox/core/tpcdi/etl", "benchbox/sql_compat"], check=True)


def render(engine, variant):
    restore()
    subprocess.run([sys.executable, "exp/use_rule.py", engine, variant], check=True)
    command = [sys.executable, "-c", PROBE, engine]
    sql = subprocess.run(command, capture_output=True, text=True, check=True).stdout.strip()
    restore()
    return sql


def mysql(engine, sql):
    command = ["docker", "compose", "-f", f"docker/{engine}/docker-compose.yml", "exec", "-T", engine]
    command += ["mysql", "-h127.0.0.1", "-P9030", "-uroot", "--batch", "--skip-column-names"]
    started = time.monotonic()
    result = subprocess.run(command, input=sql, capture_output=True, text=True)
    return result.returncode, result.stdout, result.stderr, time.monotonic() - started


def must(engine, sql):
    code, out, err, seconds = mysql(engine, sql)
    if code:
        sys.exit(f"{engine} setup failed: {err}\n{sql[:400]}")
    return out


def edge_rows():
    random.seed(1)
    rows = [("2019-02-28", "LEAP", 20, 1), ("2019-03-01", "LEAP", 19, 2), ("2020-02-28", "LEAP", 15, 5)]
    rows += [("2020-02-29", "LEAP", 14, 6), ("2021-02-28", "LEAP", 13, 7), ("2021-03-01", "LEAP", 13, 7)]
    day = dt.date(1999, 1, 1)
    while day < dt.date(2005, 3, 6):
        for symbol in ("A", "B", "GAPS", "HOLE", "SHORT", "NULLS", "ONE", "WEEKDAYS"):
            if symbol == "GAPS" and random.random() < 0.8:
                continue
            if symbol == "HOLE" and dt.date(2001, 3, 7) <= day <= dt.date(2003, 2, 28):
                continue
            if symbol == "SHORT" and day < dt.date(2004, 9, 1):
                continue
            if symbol == "ONE" and day != dt.date(2002, 5, 5):
                continue
            if symbol == "WEEKDAYS" and day.weekday() > 4:
                continue
            high = None if symbol == "NULLS" or random.random() < 0.06 else random.randint(10, 13)
            low = None if symbol == "NULLS" and day < dt.date(2001, 1, 1) else random.randint(1, 3)
            rows.append((day.isoformat(), symbol, high, low))
        day += dt.timedelta(1)
    return rows + [rows[-1]]


def setup(engine):
    values = [
        f"('{d}','{s}',1,{'NULL' if h is None else h},{'NULL' if low is None else low},1,1)"
        for d, s, h, low in edge_rows()
    ]
    must(
        engine,
        "DROP DATABASE IF EXISTS probe; CREATE DATABASE probe; DROP DATABASE IF EXISTS big; CREATE DATABASE big;",
    )
    must(engine, "USE probe; " + TABLE.format(name="DailyMarketRaw"))
    for first in range(0, len(values), 1000):
        must(engine, "USE probe; INSERT INTO DailyMarketRaw VALUES " + ",".join(values[first : first + 1000]) + ";")
    digits = ",".join(f"({n})" for n in range(10))
    must(
        engine,
        f'USE big; CREATE TABLE digit (n INT) DISTRIBUTED BY HASH(n) BUCKETS 1 PROPERTIES ("replication_num" = "1"); INSERT INTO digit VALUES {digits};',
    )
    must(engine, "USE big; " + TABLE.format(name="DailyMarketRaw"))
    must(
        engine,
        """USE big; INSERT INTO DailyMarketRaw
SELECT DATE_ADD(CAST('2015-07-06' AS DATE), INTERVAL d DAY), CONCAT('S', CAST(s AS STRING)), 1,
  CAST(10 + (s * 7919 + d * 104729) % 9973 / 100 AS DECIMAL(8,2)),
  CAST(1 + (s * 6151 + d * 3079) % 997 / 100 AS DECIMAL(8,2)), 1, 1
FROM (SELECT a.n + 10 * b.n + 100 * c.n + 1000 * e.n AS s FROM digit a, digit b, digit c, digit e) symbols,
  (SELECT a.n + 10 * b.n + 100 * c.n AS d FROM digit a, digit b, digit c) days
WHERE s < 1800 AND d < 730;""",
    )
    print(
        engine,
        "ROWS edge",
        must(engine, "SELECT COUNT(*) FROM probe.DailyMarketRaw").strip(),
        "big",
        must(engine, "SELECT COUNT(*) FROM big.DailyMarketRaw").strip(),
        flush=True,
    )


if __name__ == "__main__":
    engine = sys.argv[1]
    print(engine, "VERSION", must(engine, "SELECT @@version_comment, current_version()").strip(), flush=True)
    setup(engine)
    queries, results = {}, {}
    for variant, title in FORMS.items():
        queries[variant] = render(engine, variant)
        print(f"==== {engine} {variant} ({title})\n{queries[variant]}", flush=True)
        code, out, err, seconds = mysql(engine, f"USE probe; {queries[variant]};")
        if code:
            print(f"CHECK {engine} {variant} ERROR {err.strip()}", flush=True)
            continue
        results[variant] = Counter(out.splitlines())
        print(f"CHECK {engine} {variant} ran rows={sum(results[variant].values())}", flush=True)
        if "A" in results and variant != "A":
            missing, extra = results["A"] - results[variant], results[variant] - results["A"]
            print(f"CHECK {engine} {variant} against A: missing={sum(missing.values())} extra={sum(extra.values())}")
            for label, diff in (("missing", missing), ("extra", extra)):
                for line in sorted(diff)[:5]:
                    print(f"  {label} {line}")
    for repeat in (1, 2):
        for variant in results:
            must(engine, "DROP TABLE IF EXISTS big.out")
            create = f'USE big; CREATE TABLE out PROPERTIES ("replication_num" = "1") AS {queries[variant]};'
            code, out, err, seconds = mysql(engine, create)
            if code:
                print(f"TIME {engine} {variant} round={repeat} ERROR {err.strip()}", flush=True)
                continue
            count = must(engine, "SELECT COUNT(*) FROM big.out").strip()
            print(f"TIME {engine} {variant} round={repeat} seconds={seconds:.1f} rows={count}", flush=True)
