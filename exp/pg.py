import dataclasses
import re
import subprocess
import sys
import time
from pathlib import Path

from benchbox.core.tpcdi.etl.render import render_sql
from benchbox.sql_compat.rules.query_adapter.postgresql_tpcdi_rewrites import TPCDI_PROFILE as P


def psql(sql, db="benchbox_test"):
    r = subprocess.run(
        [
            "docker",
            "compose",
            "-f",
            "docker/postgresql/docker-compose.yml",
            "exec",
            "-T",
            "postgresql",
            "psql",
            "-U",
            "benchbox",
            "-v",
            "ON_ERROR_STOP=1",
            "-qAt",
            "-d",
            db,
        ],
        input=sql,
        capture_output=True,
        text=True,
    )
    if r.returncode:
        sys.exit(r.stderr + sql)
    return r.stdout


DB = next(
    d
    for d in psql("select datname from pg_database where not datistemplate").split()
    if psql(
        "select to_regclass('dailymarketraw') is not null and to_regclass('factmarkethistory') is not null", d
    ).strip()
    == "t"
)


def q(s):
    return psql(s, DB)


def load(batch):
    files = [str(f) for f in Path("evidence").rglob("DailyMarket*") if f"Batch{batch}" in f.parts]
    print("files", batch, files)
    columns = "dm_date text, dm_s_symb text, dm_close text, dm_high text, dm_low text, dm_vol text"
    if batch > 1:
        columns = "cdc_flag text, cdc_dsn text, " + columns
    q(f"drop table if exists raw; create table raw({columns})")
    for f in files:
        data = subprocess.run(["zstd", "-dcf", f], capture_output=True, text=True, check=True).stdout
        q("copy raw from stdin with (format csv, delimiter '|', quote E'\\b');\n" + data + "\\.\n")
    q(
        "insert into dailymarketraw(dm_date,dm_s_symb,dm_close,dm_high,dm_low,dm_vol,batchid) "
        f"select dm_date::date,dm_s_symb,dm_close::numeric,dm_high::numeric,dm_low::numeric,dm_vol::bigint,{batch} from raw"
    )


q("delete from dailymarketraw")
load(1)
load(2)
q("analyze dailymarketraw")
print("database", DB)
print(q("select batchid,count(*),count(distinct dm_s_symb),min(dm_date),max(dm_date) from dailymarketraw group by 1"))
print(q("select count(*) from factmarkethistory"))
for name in ("work_mem", "shared_buffers", "jit", "max_parallel_workers_per_gather"):
    print(name, q(f"show {name}"))


def form(sql):
    def repl(m):
        func, key = m.group(1), m.group(2)
        agg = "max" if func == "arg_max" else "min"
        k = f"{agg}({key}) OVER fifty_two_weeks"
        sign = "-" if func == "arg_max" else ""
        days = f"(({sign}{k}) % 100000000 + 100000000) % 100000000"
        return f"DATE '1800-01-01' + CAST({days} AS INTEGER)"

    return re.sub(r"(arg_max|arg_min)\(dm_date, (.*)\)\s+OVER fifty_two_weeks", repl, sql)


plain = dataclasses.replace(P, etl_rewrites=tuple(r for r in P.etl_rewrites if r[0] != "range_windows_to_self_join"))


def statement(kind, variant, table):
    sql = Path(f"benchbox/core/tpcdi/etl/{kind}/fact_market_history.sql").read_text(encoding="utf-8")
    if variant == "B":
        sql = form(sql)
    out = render_sql(sql, P if variant == "A" else plain)[0]
    out = out.replace("market_history_staging", table).replace("$batch_id", "2").replace("%(batch_id)s", "2")
    return out.replace("CREATE TEMPORARY TABLE", "CREATE UNLOGGED TABLE")


def timed(sql):
    start = time.monotonic()
    q(sql)
    return time.monotonic() - start


def compare(a, b):
    print(
        "rows",
        q(f"select count(*) from {a}").strip(),
        q(f"select count(*) from {b}").strip(),
        "diff",
        q(
            f"select (select count(*) from (select * from {a} except all select * from {b}) x) + (select count(*) from (select * from {b} except all select * from {a}) y)"
        ).strip(),
    )


def ab(kind, runs):
    for variant in "AB":
        print(f"-- {kind} {variant}\n{statement(kind, variant, 'mh_' + variant)}")
    for i in range(runs):
        for variant in "AB":
            table = "mh_" + variant
            q(f"drop table if exists {table}")
            print("TIME", kind, variant, i, round(timed(statement(kind, variant, table)), 2), flush=True)
    compare("mh_a", "mh_b")
    for variant in "AB":
        q("drop table if exists mh_x")
        print(f"== PLAN {kind} {variant}")
        print(q("explain (analyze, buffers) " + statement(kind, variant, "mh_x")))


ab("historical", 3)

ab("incremental", 3)

q("""
create table dmx as
select d::date dm_date, s dm_s_symb, 1.00::numeric(8,2) dm_close,
  case when (hashtext(s||d::text) % 17)=0 then null else (10 + abs(hashtext(s||d::text)) % 4)::numeric(8,2) end dm_high,
  case when s='NULLS' and d < '2001-01-01' then null else (1 + abs(hashtext(d::text||s)) % 3)::numeric(8,2) end dm_low,
  1::bigint dm_vol, 1 batchid
from generate_series(date '1999-01-01', date '2005-03-05', interval '1 day') d, unnest(array['A','B','C','NULLS','GAPS']) s
where not (s='GAPS' and abs(hashtext(d::text)) % 5 <> 0)
""")


def market(variant):
    sql = statement("historical", variant, "t")
    head = sql[sql.index("WITH") : sql.index("priced AS")].rstrip().rstrip(",")
    return head.replace("dailymarketraw", "dmx").replace("DailyMarketRaw", "dmx") + " SELECT * FROM market"


for variant in "AB":
    q(f"create table edge_{variant} as {market(variant)}")
compare("edge_a", "edge_b")
print(
    q(
        "select count(*), count(fiftytwoweekhighdate), count(*) filter (where dm_date in ('2000-02-28','2000-02-29','2000-03-01','2001-02-28','2001-03-01')) from edge_b"
    )
)
