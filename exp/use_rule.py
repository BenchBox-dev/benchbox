import re
import sys
from pathlib import Path

engine = sys.argv[1]
null_safe = "" if engine in ("starrocks", "doris", "pyspark") else ', "partition_null_safe": False'
columns = '{"DailyMarketRaw": {"dm_date": "DATE"}, "DimDate": {"DateValue": "DATE"}}'
rule = f'\n        ("calendar_range_extremes_to_month_blocks", {{"columns": {columns}{null_safe}}}),'
profile = Path("benchbox/sql_compat/rules/query_adapter") / f"{engine}_tpcdi_rewrites.py"
source = profile.read_text(encoding="utf-8")
old = "range_windows_to_self_join|year_range_frames_to_numeric_key"
changed, count = re.subn(
    rf'\n        \(\s*"(?:{old})",(?:[^\n]*\),|.*?\n        \),)', lambda _: rule, source, flags=re.S
)
assert count == 1, (engine, count)
profile.write_text(changed, encoding="utf-8")
