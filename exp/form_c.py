from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "benchbox/core/tpcdi/etl"
SCALE = 100000000
EPOCH = "DATE '1800-01-01'"


def _decode(key, sign):
    return f"CAST((({sign}{key}) % {SCALE} + {SCALE}) % {SCALE} AS INTEGER)"


def _combine(function, first, second, third):
    return (
        f"{function}(coalesce({first}, {second}, {third}), coalesce({second}, {third}, {first}), "
        f"coalesce({third}, {first}, {second}))"
    )


def _add_days(engine, days):
    if engine in ("starrocks", "doris"):
        return f"DATE_ADD({EPOCH}, {days})"
    return f"{EPOCH} + {days}"


def blocks(source, extra, engine):
    names = ["dm_date", "dm_s_symb", "dm_close", "dm_high", "dm_low", "dm_vol", *extra]
    plain = ", ".join(names)
    qualified = ", ".join(f"r.{name}" for name in names)
    days = f"date_diff('day', {EPOCH}, dm_date)"
    four = ("hi", "lo", "hk", "lk")
    aggregate = {"hi": "max", "lo": "min", "hk": "max", "lk": "min"}
    start = "CAST(dm_date - INTERVAL 1 YEAR + INTERVAL 1 DAY AS DATE)"
    month = "(EXTRACT(YEAR FROM dm_date) * 12 + EXTRACT(MONTH FROM dm_date))"
    start_month = f"(EXTRACT(YEAR FROM {start}) * 12 + EXTRACT(MONTH FROM {start}))"
    combined = {
        n: _combine("greatest" if aggregate[n] == "max" else "least", f"r.{n}1", f"m.{n}2", f"e.{n}3") for n in four
    }
    return f"""keyed AS (
  SELECT {plain}, {month} AS mon, {start} AS st, {start_month} AS st_mon, dm_high AS hi, dm_low AS lo,
    CAST(dm_high * 100 AS BIGINT) * {SCALE} - {days} AS hk, CAST(dm_low * 100 AS BIGINT) * {SCALE} + {days} AS lk
  FROM {source}
),
running AS (
  SELECT {plain}, mon, st, {", ".join(f"{aggregate[n]}({n}) OVER w AS {n}1" for n in four)}
  FROM keyed
  WINDOW w AS (PARTITION BY dm_s_symb, mon ORDER BY dm_date)
),
monthly AS (
  SELECT dm_s_symb, mon, {", ".join(f"{aggregate[n]}({n}) AS {n}" for n in four)}
  FROM keyed
  GROUP BY dm_s_symb, mon
),
middle AS (
  SELECT a.dm_s_symb, a.mon, {", ".join(f"{aggregate[n]}(b.{n}) AS {n}2" for n in four)}
  FROM monthly AS a
  LEFT JOIN monthly AS b ON b.dm_s_symb = a.dm_s_symb AND b.mon >= a.mon - 11 AND b.mon < a.mon
  GROUP BY a.dm_s_symb, a.mon
),
starts AS (
  SELECT DISTINCT dm_s_symb, st, st_mon FROM keyed
),
edge AS (
  SELECT s.dm_s_symb, s.st, {", ".join(f"{aggregate[n]}(p.{n}) AS {n}3" for n in four)}
  FROM starts AS s
  JOIN keyed AS p ON p.dm_s_symb = s.dm_s_symb AND p.mon = s.st_mon AND p.dm_date >= s.st
  GROUP BY s.dm_s_symb, s.st
),
joined AS (
  SELECT {qualified}, {", ".join(f"{combined[n]} AS {n}" for n in four)}
  FROM running AS r
  JOIN middle AS m ON m.dm_s_symb = r.dm_s_symb AND m.mon = r.mon
  LEFT JOIN edge AS e ON e.dm_s_symb = r.dm_s_symb AND e.st = r.st
),
blocked AS (
  SELECT {plain}, hi AS fiftytwoweekhigh, {_add_days(engine, _decode("hk", "-"))} AS fiftytwoweekhighdate,
    lo AS fiftytwoweeklow, {_add_days(engine, _decode("lk", ""))} AS fiftytwoweeklowdate
  FROM joined
)"""


def _cut(sql, start, end, body):
    a = sql.index(start)
    b = sql.index(end, a)
    return sql[:a] + body + ",\n" + sql[b:]


def rewritten(kind, engine="duckdb"):
    sql = (ROOT / kind / "fact_market_history.sql").read_text(encoding="utf-8")
    if kind == "historical":
        source = "source AS (\n  SELECT * FROM DailyMarketRaw WHERE batchid = 1\n),\n"
        sql = _cut(sql, "market AS (", "priced AS (", source + blocks("source", [], engine))
        return sql.replace("FROM market AS m", "FROM blocked AS m")
    sql = _cut(sql, "windowed AS (", "priced AS (", blocks("combined", ["in_batch"], engine))
    return sql.replace("FROM windowed AS m", "FROM blocked AS m")


if __name__ == "__main__":
    import re
    import sys

    engine = sys.argv[1]
    for kind in ("historical", "incremental"):
        (ROOT / kind / "fact_market_history.sql").write_text(rewritten(kind, engine), encoding="utf-8")
    profile = ROOT.parents[2] / "sql_compat/rules/query_adapter" / f"{engine}_tpcdi_rewrites.py"
    source = profile.read_text(encoding="utf-8")
    rules = "range_windows_to_self_join|year_range_frames_to_numeric_key"
    changed, count = re.subn(rf'\n        \(\s*"(?:{rules})",(?:[^\n]*\),|.*?\n        \),)', "", source, flags=re.S)
    assert count == 1, (engine, count)
    profile.write_text(changed, encoding="utf-8")
