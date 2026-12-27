import subprocess
import sys

PROBE = """
import importlib
import sys
from pathlib import Path
from benchbox.core.tpcdi.etl.render import render_sql
ENGINE = sys.argv[1]
profile = importlib.import_module("benchbox.sql_compat.rules.query_adapter." + ENGINE + "_tpcdi_rewrites").TPCDI_PROFILE
text = Path("benchbox/core/tpcdi/etl/historical/fact_market_history.sql").read_text(encoding="utf-8")
query = text[text.index("WITH market AS (") + len("WITH market AS ("):text.index("),\\npriced AS (")]
print(render_sql(query + " ORDER BY dm_s_symb, dm_date", profile)[0])
"""


def restore():
    subprocess.run(["git", "checkout", "-q", "--", "benchbox/core/tpcdi/etl", "benchbox/sql_compat"], check=True)


def render(engine, variant):
    restore()
    subprocess.run([sys.executable, "exp/use_rule.py", engine, variant], check=True)
    return subprocess.run([sys.executable, "-c", PROBE, engine], capture_output=True, text=True, check=True).stdout


SETUP = """
DROP DATABASE IF EXISTS probe; CREATE DATABASE probe; USE probe;
CREATE TABLE DailyMarketRaw (dm_date DATE, dm_s_symb VARCHAR(16), dm_close DECIMAL(8,2), dm_high DECIMAL(8,2),
  dm_low DECIMAL(8,2), dm_vol BIGINT, batchid INT) DISTRIBUTED BY HASH(dm_date) BUCKETS 1
  PROPERTIES ("replication_num" = "1");
INSERT INTO DailyMarketRaw VALUES
 ('2019-02-28','A',1,20,1,1,1), ('2019-03-01','A',1,19,2,1,1), ('2020-02-28','A',1,15,5,1,1),
 ('2020-02-29','A',1,14,6,1,1), ('2021-02-28','A',1,13,7,1,1), ('2021-03-01','A',1,13,7,1,1);
"""


def mysql(engine, sql):
    command = ["docker", "compose", "-f", f"docker/{engine}/docker-compose.yml", "exec", "-T", engine]
    command += ["mysql", "-h127.0.0.1", "-P9030", "-uroot", "--batch"]
    result = subprocess.run(command, input=sql, capture_output=True, text=True)
    return f"exit={result.returncode}\n{result.stdout}{result.stderr}"


if __name__ == "__main__":
    engine = sys.argv[1]
    print(engine, "SETUP", mysql(engine, SETUP))
    for variant in ("Y", "BY", "B"):
        sql = render(engine, variant)
        print(f"==== {engine} {variant}\n{sql}\n{mysql(engine, 'USE probe; ' + sql + ';')}", flush=True)
    restore()
