from __future__ import annotations

import sys
import tempfile
from pathlib import Path

from benchbox.core.tpcdi.etl.ingest_spec import IngestSpec

COLUMNS = (
    ("id", "INTEGER"),
    ("n", "INTEGER"),
    ("d", "DATE"),
    ("m", "DECIMAL(10,2)"),
    ("ts", "TIMESTAMP"),
    ("b", "BOOLEAN"),
    ("s", "SMALLINT"),
)
GOOD = "1|5|2020-01-01|1.25|2020-01-01 10:11:12|true|3"
CASES = {
    "control": [GOOD],
    "empty_fields": ["1||||||"],
    "bad_integer": [GOOD, "2|abc|2020-01-01|1.25|2020-01-01 10:11:12|true|3"],
    "overflow_integer": [GOOD, "2|99999999999|2020-01-01|1.25|2020-01-01 10:11:12|true|3"],
    "bad_date": [GOOD, "2|5|2020-13-45|1.25|2020-01-01 10:11:12|true|3"],
    "over_long_decimal": [GOOD, "2|5|2020-01-01|123456789012.25|2020-01-01 10:11:12|true|3"],
    "over_scale_decimal": [GOOD, "2|5|2020-01-01|1.23456|2020-01-01 10:11:12|true|3"],
    "bad_timestamp": [GOOD, "2|5|2020-01-01|1.25|2020-13-45 99:00:00|true|3"],
    "bad_boolean": [GOOD, "2|5|2020-01-01|1.25|2020-01-01 10:11:12|maybe|3"],
}


def adapter_for(engine: str):
    if engine == "starrocks":
        from benchbox.platforms.starrocks import StarRocksAdapter

        return StarRocksAdapter(host="localhost", port=19030, http_port=18040, database="malformed_probe")
    from benchbox.platforms.doris import DorisAdapter

    return DorisAdapter(host="localhost", port=19031, http_port=18030, be_http_port=18040, database="malformed_probe")


def main(engine: str) -> None:
    adapter = adapter_for(engine)
    connection = adapter.create_connection()
    hooks = adapter.tpcdi_hooks()
    spec = IngestSpec("probe", "|", "", "", "", False, False, COLUMNS)
    with tempfile.TemporaryDirectory() as directory:
        for name, rows in CASES.items():
            path = Path(directory) / f"{name}.txt"
            path.write_text("".join(f"{row}\n" for row in rows), encoding="utf-8")
            relation = f"probe_{name}"
            hooks.create_staging_table(connection, relation, hooks.staging_columns(spec))
            try:
                hooks.copy_file(connection, relation, spec, str(path))
            except Exception as error:
                print(f"RESULT {engine} {name}: load failed: {type(error).__name__}: {error}", flush=True)
                continue
            loaded = hooks.execute(connection, f"SELECT id, n, d, m, ts, b, s FROM {relation} ORDER BY id").fetchall()
            print(f"RESULT {engine} {name}: loaded {[tuple(map(str, row)) for row in loaded]}", flush=True)
    version = hooks.execute(connection, "SELECT version()").fetchall()
    print(f"RESULT {engine} version: {version}", flush=True)
    connection.close()
    adapter.drop_database()


if __name__ == "__main__":
    main(sys.argv[1])
