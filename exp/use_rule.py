import re
import sys
from pathlib import Path

COLUMNS = '{"DailyMarketRaw": {"dm_date": "DATE"}, "DimDate": {"DateValue": "DATE"}}'
OLD = "range_windows_to_self_join|year_range_frames_to_numeric_key"


def decoded(match):
    function, key = match.group(1), match.group(2)
    aggregate, price = ("max", "dm_high") if function == "arg_max" else ("min", "dm_low")
    extreme = f"{aggregate}({key}) OVER fifty_two_weeks"
    scaled = f"CAST({aggregate}({price}) OVER fifty_two_weeks * 100 AS BIGINT) * 100000000"
    days = f"{scaled} - {extreme}" if function == "arg_max" else f"{extreme} - {scaled}"
    return f"DATE '1800-01-01' + CAST({days} AS INTEGER)"


def native_form(sql):
    return re.sub(r"(arg_max|arg_min)\(dm_date, (.*)\)\s+OVER fifty_two_weeks", decoded, sql)


def set_rule(engine, rule):
    profile = Path("benchbox/sql_compat/rules/query_adapter") / f"{engine}_tpcdi_rewrites.py"
    source = profile.read_text(encoding="utf-8")
    changed, count = re.subn(
        rf'\n        \(\s*"(?:{OLD})",(?:[^\n]*\),|.*?\n        \),)', lambda _: rule, source, flags=re.S
    )
    assert count == 1, (engine, count)
    profile.write_text(changed, encoding="utf-8")


def apply(engine, variant):
    if variant == "A":
        return
    null_safe = "" if engine in ("starrocks", "doris", "pyspark") else ', "partition_null_safe": False'
    rules = {
        "B": "",
        "C": f'\n        ("calendar_range_extremes_to_month_blocks", {{"columns": {COLUMNS}{null_safe}}}),',
        "Y": f'\n        ("year_range_frames_to_numeric_key", {{"columns": {COLUMNS}}}),',
    }
    rules["BY"] = rules["Y"]
    if "B" in variant:
        for kind in ("historical", "incremental"):
            path = Path("benchbox/core/tpcdi/etl") / kind / "fact_market_history.sql"
            path.write_text(native_form(path.read_text(encoding="utf-8")), encoding="utf-8")
    set_rule(engine, rules[variant])


if __name__ == "__main__":
    apply(*sys.argv[1:])
