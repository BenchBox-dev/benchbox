from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import duckdb

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from compare_warehouses import NATURAL_KEYS, connect, quote

TABLES = (*NATURAL_KEYS, "dimessages", "audit")


def export_other(warehouse: Path, reference: Path, target: Path) -> None:
    names = duckdb.connect(str(reference), read_only=True)
    canonical = {name.lower(): name for (name,) in names.execute("SHOW TABLES").fetchall()}
    names.close()
    directories = {path.name.lower(): path for path in (warehouse / "tpcdi_seq").iterdir()}
    connection = duckdb.connect(str(target))
    connection.execute("INSTALL delta")
    connection.execute("LOAD delta")
    connection.execute("SET TimeZone = 'UTC'")
    for table in TABLES:
        if table not in directories:
            print("missing on other side:", table, flush=True)
            continue
        connection.execute(
            f"CREATE TABLE {quote(canonical[table])} AS SELECT * FROM delta_scan('{directories[table]}')"
        )
    connection.execute("ALTER TABLE Prospect ALTER income TYPE INTEGER")
    connection.close()


def show(connection: duckdb.DuckDBPyConnection, title: str, query: str) -> None:
    cursor = connection.execute(query)
    print(f"--- {title}")
    print([column[0] for column in cursor.description])
    for row in cursor.fetchall():
        print(row)


def samples(left: Path, right: Path, report: dict) -> None:
    connection = connect(left, right)
    for table in report["tables"]:
        lowered = table["table"].lower()
        name = quote(table["table"])
        key = table["key"]
        for difference in table["differences"]:
            if not difference["unexplained"]:
                continue
            title = f"{table['table']} {difference['kind']} {difference['subject']}"
            on = " AND ".join(f"l.{column} IS NOT DISTINCT FROM r.{column}" for column in key)
            try:
                if lowered == "dimessages":
                    fields = "batchid, messagetype, messagesource, messagetext"
                    show(
                        connection,
                        title,
                        f"SELECT * FROM (SELECT {fields}, count(*) n FROM lhs.main.{name} GROUP BY ALL) l "
                        f"FULL JOIN (SELECT {fields}, count(*) n FROM rhs.main.{name} GROUP BY ALL) r "
                        f"USING ({fields}) WHERE l.n IS DISTINCT FROM r.n ORDER BY ALL LIMIT 60",
                    )
                elif difference["kind"] == "column_value":
                    column = quote(difference["subject"])
                    keys = ", ".join(f"l.{item}" for item in key)
                    show(
                        connection,
                        title,
                        f"SELECT {keys}, l.{column} AS benchbox, r.{column} AS other "
                        f"FROM lhs.main.{name} l JOIN rhs.main.{name} r ON {on} "
                        f"WHERE CAST(l.{column} AS VARCHAR) IS DISTINCT FROM CAST(r.{column} AS VARCHAR) "
                        f"ORDER BY ALL LIMIT 8",
                    )
                elif difference["kind"].startswith("rows_only"):
                    own, other = ("lhs", "rhs") if difference["kind"] == "rows_only_left" else ("rhs", "lhs")
                    if key:
                        match = " AND ".join(f"t.{column} IS NOT DISTINCT FROM o.{column}" for column in key)
                        query = (
                            f"SELECT t.* FROM {own}.main.{name} t WHERE NOT EXISTS "
                            f"(SELECT 1 FROM {other}.main.{name} o WHERE {match}) ORDER BY ALL LIMIT 8"
                        )
                    else:
                        query = f"SELECT * FROM {own}.main.{name} EXCEPT ALL SELECT * FROM {other}.main.{name} LIMIT 8"
                    show(connection, title, query)
            except duckdb.Error as error:
                print("sample failed", title, error)
    connection.close()


def main(run: Path) -> int:
    export = run / "export"
    worst = 0
    for snapshot in (1, 2, 3):
        left = export / f"benchbox_s{snapshot}.duckdb"
        right = export / f"other_s{snapshot}.duckdb"
        export_other(run / "snapshots" / f"s{snapshot}", left, right)
        output = export / f"compare_s{snapshot}.json"
        command = [sys.executable, str(HERE.parent / "compare_warehouses.py"), str(left), str(right)]
        command += ["--json", str(output)] + (["--audit"] if snapshot == 3 else [])
        print(f"================ snapshot {snapshot}", flush=True)
        status = subprocess.run(command, check=False).returncode
        print(f"snapshot {snapshot} exit status {status}", flush=True)
        worst = max(worst, status)
        report = json.loads(output.read_text(encoding="utf-8"))
        for table in report["tables"]:
            found = [
                (d["kind"], d["subject"], d["count"], d["unexplained"], d["accepted_by"]) for d in table["differences"]
            ]
            print("RESULT", snapshot, table["table"], table["left_rows"], table["right_rows"], found)
        samples(left, right, report)
        sys.stdout.flush()
    return worst


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1])))
