import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import duckdb

ROOT = Path("/tmp/exact/obt051")
WORKTREE = "/Users/joe/Developer/worktrees/BenchBox.wt-feat-adopt-datagen-051-source-parts"


def load(scale: str, name: str, extra: list[str]) -> Path:
    home = ROOT / name
    shutil.rmtree(home, ignore_errors=True)
    home.mkdir(parents=True)
    command = [
        "uv",
        "run",
        "--no-sync",
        "--",
        "benchbox",
        "run",
        "--platform",
        "duckdb",
        "--benchmark",
        "tpcds_obt",
        "--scale",
        scale,
        "--phases",
        "generate,load",
        "--output",
        str(home / "data"),
        *extra,
    ]
    done = subprocess.run(
        command,
        cwd=WORKTREE,
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "BENCHBOX_OUTPUT_DIR": str(home / "runs"), "BENCHBOX_RESULTS_DIR": str(home / "results")},
    )
    if done.returncode:
        print(done.stdout[-3000:], done.stderr[-3000:])
        raise SystemExit(f"{name} load failed")
    data = sorted(p.name for p in (home / "data").rglob("*sales_returns_obt*") if p.suffix != ".json" and p.is_file())
    databases = list(home.rglob("*.duckdb"))
    print(name, "files", data, "databases", [str(p) for p in databases], flush=True)
    assert len(databases) == 1
    return databases[0]


def compare_split(scale: str, parts: int) -> bool:
    plain = load(scale, "plain", [])
    split = load(scale, "split", ["--file-layout", f"parts={parts}"])
    connection = duckdb.connect()
    connection.execute("SET memory_limit='3GB'")
    connection.execute(f"SET temp_directory='{ROOT / 'spill'}'")
    connection.execute(f"ATTACH '{plain}' AS a (READ_ONLY)")
    connection.execute(f"ATTACH '{split}' AS b (READ_ONLY)")
    table = next(
        r[0]
        for r in connection.execute(
            "SELECT table_name FROM duckdb_tables() WHERE database_name='a' AND table_name LIKE '%obt%'"
        ).fetchall()
    )
    schemas = [connection.execute(f"DESCRIBE {side}.main.{table}").fetchall() for side in "ab"]
    counts = [connection.execute(f"SELECT count(*) FROM {side}.main.{table}").fetchone()[0] for side in "ab"]
    grouped = "SELECT hash(t) h, count(*) n FROM {side}.main.{table} t GROUP BY 1"
    a, b = (grouped.format(side=side, table=table) for side in "ab")
    difference = connection.execute(
        f"SELECT count(*) FROM (({a}) EXCEPT ({b}) UNION ALL (({b}) EXCEPT ({a})))"
    ).fetchone()[0]
    distinct = connection.execute(f"SELECT count(*) FROM ({a})").fetchone()[0]
    same = schemas[0] == schemas[1] and counts[0] == counts[1] > 0 and difference == 0
    print(
        json.dumps(
            {
                "scale": scale,
                "parts": parts,
                "columns": len(schemas[0]),
                "rows": counts,
                "distinct_rows": distinct,
                "row_differences": difference,
                "identical": same,
            }
        ),
        flush=True,
    )
    return same


if __name__ == "__main__":
    ROOT.mkdir(parents=True, exist_ok=True)
    try:
        identical = compare_split(sys.argv[1], int(sys.argv[2]))
    finally:
        shutil.rmtree(ROOT, ignore_errors=True)
    print("ALL IDENTICAL" if identical else "DIFFERENCES FOUND")
    sys.exit(0 if identical else 1)
