import json
import os
import subprocess
import sys
from collections import defaultdict
from pathlib import Path
from time import monotonic

HEAD = "160cb7676b069fdd5b8857836a23f2fac61786c3"
DECEMBER = "07cd1c13fef2ed909f9096e3b99cbeb7d36f972f"
BEFORE_EXACT = "8f2fe0ffed"
PANDAS_OPS = "benchbox/core/dataframe/pandas_ops.py"
DECIMALS = "benchbox/platforms/dataframe/dask_decimals.py"
FLOAT_LINE = 'return to_units(values).astype("float64[pyarrow]") / float(10**kind.scale)'

COMMITS = {
    "december": (DECEMBER, ()),
    "before-5506": (BEFORE_EXACT, ()),
    "after-5506": ("cb22688e60", ()),
    "before-5616": ("db3cb3c571^", ()),
    "after-5616": ("db3cb3c571", ()),
    "develop": ("39cd2df6f0", ()),
    "head": (HEAD, ()),
}
VARIANTS = {
    "december": (DECEMBER, ()),
    "head": (HEAD, ()),
    "head-numpy-floats": (
        HEAD,
        (
            (
                PANDAS_OPS,
                FLOAT_LINE,
                '(to_units(values).astype("float64[pyarrow]") / float(10**kind.scale)).astype("float64")',
            ),
        ),
    ),
    "head-old-cast": (HEAD, ((PANDAS_OPS, FLOAT_LINE, 'return values.astype("float64")'),)),
    "head-no-plugin": (
        HEAD,
        (
            (
                DECIMALS,
                "        global _users, _dask_from_arrow\n",
                "        global _users, _dask_from_arrow\n        return\n",
            ),
            (DECIMALS, "        global _users\n", "        global _users\n        return\n"),
        ),
    ),
    "head-no-materialize": (
        HEAD,
        (
            (
                PANDAS_OPS,
                "def materialize_result(result: Any) -> Any:\n",
                "def materialize_result(result: Any) -> Any:\n    return result\n",
            ),
        ),
    ),
    "head-old-queries": (HEAD, "benchbox/core/tpcds/dataframe_queries/queries.py"),
}
NEW = "eeacab5e1e"
PANDAS_DF = "benchbox/platforms/dataframe/pandas_df.py"
TYPES = "        decimal_types, integer_types = _pandas_exact_types(names, column_types)\n"
PANDAS = {
    "december": (DECEMBER, ()),
    "new": (NEW, ()),
    "new-plain-text": (NEW, ((PANDAS_DF, TYPES, "        decimal_types, integer_types = {}, {}\n"),)),
    "new-plain-integers": (
        NEW,
        (
            (
                PANDAS_DF,
                TYPES,
                "        decimal_types, integer_types = _pandas_exact_types(names, column_types)[0], {}\n",
            ),
        ),
    ),
}
CELLS = {
    "commits": ("dask-df", "tpcds", 0.1, "18,66"),
    "variants": ("dask-df", "tpcds", 0.1, "18,66"),
    "pandas": ("pandas-df", "tpcds", 1.0, "7,13,19,39,48,67,72,78"),
}
CELL = """
import sys
from pathlib import Path
from tests.uat.runner import run_cell
r = run_cell(platform=sys.argv[1], benchmark=sys.argv[2], scale=float(sys.argv[3]), timeout_s=900, memory_limit_gib=13,
    phases="load,power", log_dir=Path("proof-logs"), extra_args=("--queries", sys.argv[4]))
print("CELL", r.status, round(r.elapsed_s, 1), r.result_path)
"""


def run(command: list[str], cwd: Path) -> str:
    env = {**os.environ, "PYTHONPATH": str(cwd)}
    done = subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True, check=False)
    if done.returncode:
        print(command[:4], "exit", done.returncode, (done.stdout + done.stderr)[-1200:], flush=True)
    return done.stdout


def prepare(source: Path, name: str, revision: str, change: object) -> Path:
    tree = source.parent / f"tree-{name}"
    run(["git", "worktree", "add", "--detach", str(tree), revision], source)
    if isinstance(change, str):
        run(["git", "checkout", BEFORE_EXACT, "--", change], tree)
        change = ()
    for file, old, new in change:
        path = tree / file
        text = path.read_text(encoding="utf-8")
        assert old in text, (name, file)
        replacement = new if new.startswith((" ", "def", "return")) else f"return {new}"
        path.write_text(text.replace(old, replacement, 1), encoding="utf-8")
    run(["uv", "sync", "--quiet", "--group", "dev", "--extra", "duckdb", "--extra", "dataframe-all"], tree)
    return tree


def query_times(node: object, found: dict[str, list[float]]) -> None:
    if isinstance(node, dict):
        name, spent = node.get("id", node.get("query_id")), node.get("ms", node.get("execution_time_ms"))
        if name is not None and isinstance(spent, (int, float)):
            found[str(name)].append(float(spent) / 1000)
        for value in node.values():
            query_times(value, found)
    elif isinstance(node, list):
        for value in node:
            query_times(value, found)


def main(group: str) -> None:
    source = Path.cwd()
    trees = {
        name: prepare(source, name, *spec)
        for name, spec in {"commits": COMMITS, "variants": VARIANTS, "pandas": PANDAS}[group].items()
    }
    model = next(
        line for line in Path("/proc/cpuinfo").read_text(encoding="utf-8").splitlines() if "model name" in line
    )
    print("CPU", model.split(":", 1)[1].strip(), flush=True)
    for attempt in (1, 2):
        for name, tree in trees.items():
            started = monotonic()
            output = run(["uv", "run", "--no-sync", "--", "python", "-c", CELL, *map(str, CELLS[group])], tree)
            cell = next((line for line in output.splitlines() if line.startswith("CELL")), "CELL none 0 None")
            found: dict[str, list[float]] = defaultdict(list)
            result = Path(cell.split()[-1])
            result = result if result.is_absolute() else tree / result
            if result.is_file():
                query_times(json.loads(result.read_text(encoding="utf-8")), found)
            times = " ".join(
                f"Q{key}={sum(value) / len(value):.2f}/{min(value):.2f}" for key, value in sorted(found.items())
            )
            print(f"BISECT {group} {attempt} {name} {cell.split()[1]} {monotonic() - started:.0f}s {times}", flush=True)


if __name__ == "__main__":
    main(sys.argv[1])
