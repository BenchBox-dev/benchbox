import json
import os
import subprocess
import sys
import tempfile
import urllib.request
from importlib import import_module
from importlib.metadata import version
from pathlib import Path

HERE = Path(__file__).resolve().parent
RELEASES = ("0.6.0", "0.6.1")
INTERRUPTED = 75
ADAPTERS = {"duckdb": "DuckDBAdapter", "postgresql": "PostgreSQLAdapter"}
STOPS = {
    "mid-load": ({"duckdb": "run_post_load_tunings", "postgresql": "_group_files_into_copy_sessions"}, 3),
    "before-last-tuning-step": (dict.fromkeys(ADAPTERS, "run_post_load_tunings"), 8),
}


def release_command(release: str, platform: str, *arguments: str, stop: str = "") -> list[str]:
    command = ["uvx", "--from", f"benchbox[{platform}]=={release}", "python", "-I", str(Path(__file__).resolve())]
    return [*command, stop or "run", release, "run", "--platform", platform, *arguments]


def _require_release(release: str) -> None:
    benchbox = import_module("benchbox")
    installed = Path(benchbox.__file__).resolve()
    if version("benchbox") != release or not installed.is_relative_to(Path(sys.prefix).resolve()):
        raise SystemExit(f"Expected the released benchbox {release}, but loaded {installed}")


def _stop_while_loading(platform: str, stop: str) -> None:
    steps, last_call = STOPS[stop]
    adapter = getattr(import_module(f"benchbox.platforms.{platform}"), ADAPTERS[platform])
    original = getattr(adapter, steps[platform])
    calls = []

    def stop_at_last_call(*args, **kwargs):
        calls.append(None)
        if len(calls) == last_call:
            os._exit(INTERRUPTED)
        return original(*args, **kwargs)

    setattr(adapter, steps[platform], stop_at_last_call)


def _run_release(mode: str, release: str, arguments: list[str]) -> None:
    _require_release(release)
    if mode != "run":
        _stop_while_loading(arguments[arguments.index("--platform") + 1], mode)
    sys.argv = ["benchbox", *arguments]
    import_module("benchbox.cli.main").main()


def _read_database(release: str, database: str) -> None:
    _require_release(release)
    connection = import_module("duckdb").connect(database, read_only=True)
    records, data_tables = {}, {}
    for name, ddl in connection.execute("SELECT table_name, sql FROM duckdb_tables() ORDER BY table_name").fetchall():
        if name.startswith("benchbox_"):
            rows = connection.execute(f'SELECT * FROM "{name}" ORDER BY ALL').fetchall()
            records[name] = {"ddl": ddl, "rows": rows}
        else:
            data_tables[name] = connection.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]
    print(json.dumps({"records": records, "data_tables": data_tables}, default=str))


def _load(release: str, work: Path, tuning: str, *, stop: str = "") -> None:
    tuning_option = tuning if tuning == "notuning" else str(HERE / tuning)
    phases = "maintenance" if stop == "refresh" else "generate,load"
    command = release_command(
        release,
        "duckdb",
        *("--benchmark", "tpch", "--scale", "0.01", "--phases", phases, "--tuning", tuning_option),
        *("--non-interactive", "--output", str(work / "output")),
        stop=stop if stop in STOPS else "",
    )
    environment = {**os.environ, "BENCHBOX_RESULTS_DIR": str(work / "results")}
    completed = subprocess.run(command, cwd=work, env=environment, capture_output=True, text=True)
    expected = INTERRUPTED if stop in STOPS else 0
    if completed.returncode != expected:
        raise SystemExit(f"{release} {tuning} {stop}: {completed.stdout[-4000:]}{completed.stderr[-4000:]}")


CASES = {
    "tuned_columns": [("tpch.yaml", "")],
    "constraints_only": [("constraints.yaml", "")],
    "interrupted": [("tpch.yaml", "mid-load")],
    "interrupted_constraints_only": [("constraints.yaml", "mid-load")],
    "untuned": [("notuning", "")],
    "refreshed": [("notuning", ""), ("notuning", "refresh")],
}


def _wheel_sha256(release: str) -> str:
    with urllib.request.urlopen(f"https://pypi.org/pypi/benchbox/{release}/json") as response:
        files = json.load(response)["urls"]
    return next(file["digests"]["sha256"] for file in files if file["packagetype"] == "bdist_wheel")


def _format(release: str, wheel_sha256: str, cases: dict[str, dict]) -> str:
    lines = ["{", f' "release": "{release}",', f' "wheel_sha256": "{wheel_sha256}",', ' "cases": {']
    for case_number, (case, exported) in enumerate(cases.items()):
        lines += [f'  "{case}": {{', f'   "data_tables": {json.dumps(exported["data_tables"])},', '   "records": {']
        for table_number, (table, record) in enumerate(exported["records"].items()):
            lines += [f'    "{table}": {{', f'     "ddl": {json.dumps(record["ddl"])},', '     "rows": [']
            lines += [",\n".join(f"      {json.dumps(row)}" for row in record["rows"]), "     ]"]
            lines.append("    }" + ("," if table_number + 1 < len(exported["records"]) else ""))
        lines += ["   }", "  }" + ("," if case_number + 1 < len(cases) else "")]
    return "\n".join([*lines, " }", "}", ""])


def export() -> None:
    for release in RELEASES:
        with tempfile.TemporaryDirectory(prefix="benchbox-released-") as directory:
            work = Path(directory)
            os.environ["UV_CACHE_DIR"] = str(work / "uv-cache")
            cases = {}
            for case, loads in CASES.items():
                case_work = work / case
                case_work.mkdir()
                for tuning, stop in loads:
                    _load(release, case_work, tuning, stop=stop)
                (database,) = case_work.rglob("*.duckdb")
                command = ["uvx", "--from", f"benchbox[duckdb]=={release}", "python", "-I", str(Path(__file__))]
                command += ["read", release, str(database)]
                completed = subprocess.run(command, cwd=case_work, capture_output=True, text=True, check=True)
                cases[case] = json.loads(completed.stdout.splitlines()[-1])
            text = _format(release, _wheel_sha256(release), cases)
            (HERE / f"benchbox_{release.replace('.', '_')}.json").write_text(text, encoding="utf-8")


if __name__ == "__main__":
    if len(sys.argv) == 1:
        export()
    elif sys.argv[1] == "read":
        _read_database(sys.argv[2], sys.argv[3])
    else:
        _run_release(sys.argv[1], sys.argv[2], sys.argv[3:])
