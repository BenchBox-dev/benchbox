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
    files = sorted(Path("evidence").rglob(f"Batch{batch}/DailyMarket.txt"), key=lambda f: "sf1__" not in str(f))[:1]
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


def blocks(source, extra):
    hk = "CAST(dm_high * 100 AS BIGINT) * 100000000 - (dm_date - DATE '1800-01-01')"
    lk = "CAST(dm_low * 100 AS BIGINT) * 100000000 + (dm_date - DATE '1800-01-01')"
    hd = "((-h) % 100000000 + 100000000) % 100000000"
    ld = "(l % 100000000 + 100000000) % 100000000"
    return f"""keyed AS (SELECT *, row_number() OVER () AS rid, CAST(date_trunc('month', dm_date) AS DATE) AS mon,
 CAST(dm_date - INTERVAL '1 year -1 day' AS DATE) AS st, {hk} AS hk, {lk} AS lk FROM {source}),
running AS (SELECT *, max(hk) OVER w AS h1, min(lk) OVER w AS l1 FROM keyed WINDOW w AS (PARTITION BY dm_s_symb, mon ORDER BY dm_date)),
monthly AS (SELECT dm_s_symb, mon, max(hk) AS h, min(lk) AS l FROM keyed GROUP BY dm_s_symb, mon),
middle AS (SELECT dm_s_symb, mon, max(h) OVER w AS h2, min(l) OVER w AS l2 FROM monthly
 WINDOW w AS (PARTITION BY dm_s_symb ORDER BY mon RANGE BETWEEN INTERVAL '11 months' PRECEDING AND INTERVAL '1 month' PRECEDING)),
edge AS (SELECT c.rid, max(p.hk) AS h3, min(p.lk) AS l3 FROM keyed AS c JOIN keyed AS p
 ON p.dm_s_symb = c.dm_s_symb AND p.mon = CAST(date_trunc('month', c.st) AS DATE) AND p.dm_date >= c.st GROUP BY c.rid),
joined AS (SELECT r.dm_date, r.dm_s_symb, r.dm_close, r.dm_high, r.dm_low, r.dm_vol{extra},
 greatest(r.h1, m.h2, e.h3) AS h, least(r.l1, m.l2, e.l3) AS l
 FROM running AS r JOIN middle AS m ON m.dm_s_symb = r.dm_s_symb AND m.mon = r.mon LEFT JOIN edge AS e ON e.rid = r.rid),
blocked AS (SELECT dm_date, dm_s_symb, dm_close, dm_high, dm_low, dm_vol{extra},
 CAST(CAST((h + {hd}) / 100000000 AS NUMERIC) / 100 AS NUMERIC(8,2)) AS fiftytwoweekhigh,
 DATE '1800-01-01' + CAST({hd} AS INTEGER) AS fiftytwoweekhighdate,
 CAST(CAST((l - {ld}) / 100000000 AS NUMERIC) / 100 AS NUMERIC(8,2)) AS fiftytwoweeklow,
 DATE '1800-01-01' + CAST({ld} AS INTEGER) AS fiftytwoweeklowdate
 FROM joined)"""


def cut(sql, start, end, body):
    a = sql.index(start)
    b = sql.index(end, a)
    return sql[:a] + body + ", " + sql[b:]


def statement(kind, variant, table):
    sql = Path(f"benchbox/core/tpcdi/etl/{kind}/fact_market_history.sql").read_text(encoding="utf-8")
    if variant != "A":
        sql = form(sql)
    out = render_sql(sql, P if variant == "A" else plain)[0]
    if variant == "C":
        if kind == "historical":
            out = cut(
                out,
                "market AS (",
                "priced AS (",
                "source AS (SELECT * FROM DailyMarketRaw WHERE batchid = 1), " + blocks("source", ""),
            )
            out = out.replace("FROM market AS m", "FROM blocked AS m")
        else:
            out = cut(out, "windowed AS (", "priced AS (", blocks("combined", ", in_batch"))
            out = out.replace("FROM windowed AS m", "FROM blocked AS m")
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
    for variant in "ABC":
        print(f"-- {kind} {variant}\n{statement(kind, variant, 'mh_' + variant)}")
    for i in range(runs):
        for variant in "ABC":
            table = "mh_" + variant
            q(f"drop table if exists {table}")
            print("TIME", kind, variant, i, round(timed(statement(kind, variant, table)), 2), flush=True)
    compare("mh_a", "mh_b")
    compare("mh_a", "mh_c")
    for variant in "BCA":
        q("drop table if exists mh_x")
        print(f"== PLAN {kind} {variant}")
        print(q("explain (analyze, buffers) " + statement(kind, variant, "mh_x")))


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
    return head.replace("dailymarketraw", "dmx").replace("DailyMarketRaw", "dmx") + (
        " SELECT * FROM blocked" if variant == "C" else " SELECT * FROM market"
    )


for variant in "ABC":
    q(f"create table edge_{variant} as {market(variant)}")
compare("edge_a", "edge_b")
compare("edge_a", "edge_c")
print(
    q(
        "select count(*), count(fiftytwoweekhighdate), count(*) filter (where dm_date in ('2000-02-28','2000-02-29','2000-03-01','2001-02-28','2001-03-01')) from edge_b"
    )
)

ab("historical", 3)

ab("incremental", 3)
