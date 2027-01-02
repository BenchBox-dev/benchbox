from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests.unit.workflows.test_docker_integration_workflow import _load_workflow, _run_plan_capture_step, _triggers
from tests.utilities.posix_shell import run_posix_shell, skip_without_posix_shell

pytestmark = [pytest.mark.unit, pytest.mark.medium]


@pytest.mark.parametrize(
    ("required", "additional", "exit_code", "expected"),
    [
        (8, [], 0, 0),
        (8, ["PASSED"], 0, 0),
        (8, ["SKIPPED"], 0, 1),
        (8, ["SKIPPED PASSED flag"], 0, 1),
        (8, ["XFAIL"], 0, 1),
        (8, [], 1, 1),
        (4, ["SKIPPED"] * 4, 0, 1),
        (7, ["PASSED"], 0, 1),
        (0, ["SKIPPED"] * 8, 0, 1),
        (0, [], 0, 1),
    ],
)
def test_embedded_capture_requires_both_modes_and_all_shapes(tmp_path, required, additional, exit_code, expected):
    cases = [
        f'<testcase name="test_live_{mode}_semantics[{shape}]"/>'
        for mode in ("plan", "pipeline")
        for shape in ("scan_filter", "join", "aggregate", "union")
    ][:required]
    for i, status in enumerate(additional):
        outcome = {"PASSED": "", "XFAIL": '<skipped type="pytest.xfail"/>'}.get(status, "<skipped/>")
        cases.append(f'<testcase name="test_live_plan_semantics[extra{i} {status}]">{outcome}</testcase>')
    output = "<testsuites><testsuite>" + "".join(cases) + "</testsuite></testsuites>"
    _run_plan_capture_step(tmp_path, "chdb", output, exit_code, expected)


def _select_step() -> dict[str, Any]:
    return next(step for step in _load_workflow()["jobs"]["validate-input"]["steps"] if step.get("id") == "select")


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.test", *args],
        cwd=repo,
        check=True,
        capture_output=True,
    )


PYPROJECT = """[project]
name = "x"
version = "1"
dependencies = ["duckdb>=1"]
optional-dependencies.clickhouse = ["chdb>=4.5.0"]

[dependency-groups]
dev = [
    "adbc-driver-gizmosql>=2.0.13,<3",
    "adbc-driver-hardcharger>=2.7.2,<3",
    "chdb>=4.5.0",
    "gizmosql==1.39.0",
    "hardcharger==2.15.1",
    "pytest>=8",
]
"""
LOCK = """version = 1

[[package]]
name = "gizmosql"
version = "1.39.0"

[[package]]
name = "hardcharger"
version = "2.15.1"

[[package]]
name = "pytest"
version = "8.0.0"
"""
LOCK += '\n[[package]]\nname = "chdb-core"\nversion = "1.0.0"\n'
LOCK += '\n[[package]]\nname = "chdb-core"\nversion = "2.0.0"\n'


def _base_repo(repo: Path, project: str) -> Path:
    skip_without_posix_shell()
    base = {
        "pyproject.toml": project,
        "uv.lock": LOCK,
        "benchbox/platforms/gizmosql.py": "a\n",
        "benchbox/platforms/hardcharger.py": "a\n",
        "benchbox/platforms/trino.py": "a\n",
        "README.md": "a\n",
    }
    _git(repo, "init", "-q")
    for name, text in base.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    return repo


@pytest.fixture(scope="module")
def base_repo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return _base_repo(tmp_path_factory.mktemp("base"), PYPROJECT)


def _commit_changes(repo: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "change")


def _selection(
    tmp_path: Path,
    files: dict[str, str] | None = None,
    *,
    event: str = "pull_request",
    schedule: str = "",
    services: str = "",
    base: Path | None = None,
) -> dict[str, str]:
    skip_without_posix_shell()
    repo = tmp_path / "repo"
    if files is not None:
        assert base is not None
        shutil.copytree(base, repo)
        _commit_changes(repo, files)
    else:
        repo.mkdir(parents=True)
    output = tmp_path / "output.txt"
    output.write_text("", encoding="utf-8")
    result = run_posix_shell(
        _select_step()["run"],
        cwd=repo,
        env={
            "PATH": os.environ["PATH"],
            "GITHUB_OUTPUT": str(output),
            "EVENT_NAME": event,
            "EVENT_SCHEDULE": schedule,
            "SERVICES": services,
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())


def _running(outputs: dict[str, str]) -> set[str]:
    return {key.removeprefix("run_") for key, value in outputs.items() if key.startswith("run_") and value == "true"}


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        ({"benchbox/platforms/gizmosql.py": "b\n"}, {"gizmosql"}),
        ({"benchbox/platforms/hardcharger.py": "b\n"}, {"hardcharger"}),
        ({"tests/integration/platforms/test_hardcharger_live.py": "x\n"}, {"hardcharger"}),
        ({"benchbox/platforms/gizmosql_helpers.py": "x\n"}, {"gizmosql"}),
        ({"benchbox/platforms/gizmosql_v2.py": "x\n", "README.md": "b\n"}, {"gizmosql"}),
        ({"benchbox/platforms/hardcharger_v2.py": "x\n", "changelog.d/adapter.json": "{}"}, {"hardcharger"}),
        ({"pyproject.toml": PYPROJECT.replace("pytest>=8", "pytest>=9"), "README.md": "b\n"}, set()),
        ({"benchbox/platforms/base/arrow_ingest.py": "x\n"}, {"gizmosql", "hardcharger"}),
        ({"benchbox/platforms/base/duckdb_dialect.py": "x\n"}, {"gizmosql", "hardcharger"}),
        ({"benchbox/platforms/base/external_objects.py": "x\n"}, {"gizmosql", "hardcharger"}),
        ({"benchbox/platforms/base/external_scan.py": "x\n"}, {"hardcharger"}),
        (
            {".github/workflows/docker-integration.yml": "x\n"},
            {"clickhouse", "trino", "presto", "singlestore", "firebolt", "cedardb", "gizmosql", "hardcharger"},
        ),
        ({"tests/integration/platforms/test_gizmosql_tpch_live.py": "x\n"}, {"gizmosql"}),
        (
            {"tests/integration/platforms/open_table_parity.py": "x\n"},
            {"clickhouse", "trino", "presto", "singlestore", "firebolt", "cedardb"},
        ),
        (
            {"tests/integration/_live_plan_shapes.py": "x\n"},
            {"clickhouse", "trino", "presto", "singlestore", "firebolt", "cedardb"},
        ),
        ({"pyproject.toml": PYPROJECT.replace("chdb>=4.5.0", "chdb>=4.6.0")}, {"clickhouse"}),
        ({"pyproject.toml": PYPROJECT + '\n[tool.uv]\noverride-dependencies = ["chdb==4.5.0"]'}, {"clickhouse"}),
        ({"pyproject.toml": PYPROJECT + '\n[tool.uv]\nconstraint-dependencies = ["chDB_Core>=2"]'}, {"clickhouse"}),
        ({"pyproject.toml": PYPROJECT + '\n[tool.uv.sources]\nchdb = { path = "local" }'}, {"clickhouse"}),
        ({"pyproject.toml": PYPROJECT + '\n[tool.uv]\noverride-dependencies = ["filelock>=4.3"]'}, set()),
        ({"uv.lock": LOCK.replace('name = "pytest"', 'name = "chdb"')}, {"clickhouse"}),
        ({"pyproject.toml": PYPROJECT.replace('    "chdb>=4.5.0",', "")}, {"clickhouse"}),
        ({"uv.lock": LOCK.replace('version = "1.0.0"', 'version = "1.0.1"')}, {"clickhouse"}),
        ({"pyproject.toml": PYPROJECT.replace("gizmosql==1.39.0", "gizmosql==1.40.0")}, {"gizmosql"}),
        (
            {"pyproject.toml": PYPROJECT.replace("adbc-driver-hardcharger>=2.7.2", "adbc-driver-hardcharger>=2.8")},
            {"hardcharger"},
        ),
        (
            {
                "pyproject.toml": PYPROJECT.replace("hardcharger==2.15.1", "hardcharger==2.16.0"),
                "uv.lock": LOCK.replace('version = "2.15.1"', 'version = "2.16.0"'),
            },
            {"hardcharger"},
        ),
        ({"uv.lock": LOCK.replace('version = "8.0.0"', 'version = "8.1.0"')}, set()),
        ({"pyproject.toml": PYPROJECT.replace("pytest>=8", "pytest>=9")}, set()),
        (
            {"benchbox/platforms/trino.py": "b\n"},
            {"clickhouse", "trino", "presto", "singlestore", "firebolt", "cedardb"},
        ),
        (
            {"benchbox/platforms/trino.py": "b\n", "benchbox/platforms/gizmosql.py": "b\n"},
            {"clickhouse", "trino", "presto", "singlestore", "firebolt", "cedardb", "gizmosql"},
        ),
    ],
)
def test_pull_request_selects_live_platforms_only_for_their_adapter_tests_or_pins(
    tmp_path: Path, base_repo: Path, files: dict[str, str], expected: set[str]
) -> None:
    assert _running(_selection(tmp_path, files, base=base_repo)) == expected


def test_live_selection_tracks_transitive_chdb_dependencies_of_dev(tmp_path: Path) -> None:
    include = '    {include-group = "embedded"},'
    original = PYPROJECT.replace('    "chdb>=4.5.0",', include)
    original += 'embedded = [{include-group = "chdb_local"}]\nchdb-local = ["chdb>=4.5.0"]\n'
    changed = original.replace(include, "")
    base = tmp_path / "base"
    base.mkdir()
    _base_repo(base, original)
    assert _running(_selection(tmp_path, {"pyproject.toml": changed}, base=base)) == {"clickhouse"}


def test_scheduled_runs_split_daily_services_from_weekly_live_platforms(tmp_path: Path) -> None:
    schedules = _triggers(_load_workflow())["schedule"]
    weekly = next(entry["cron"] for entry in schedules if entry["cron"].endswith("* * 0"))
    weekly_outputs = _selection(tmp_path / "weekly", event="schedule", schedule=weekly)
    assert _running(weekly_outputs) == {"gizmosql", "hardcharger"}
    assert set(weekly_outputs["deselected"].split(",")) == {
        "postgres",
        "postgres17",
        "clickhouse",
        "trino",
        "presto",
        "singlestore",
        "firebolt",
        "cedardb",
    }
    daily = next(entry["cron"] for entry in schedules if entry["cron"] != weekly)
    daily_outputs = _selection(tmp_path / "daily", event="schedule", schedule=daily)
    assert _running(daily_outputs) == {
        "postgres",
        "postgres17",
        "clickhouse",
        "trino",
        "presto",
        "singlestore",
        "firebolt",
        "cedardb",
    }
    assert daily_outputs["deselected"] == "gizmosql,hardcharger"


def test_dispatch_accepts_live_platforms_and_all_selects_them(tmp_path: Path) -> None:
    only = _selection(tmp_path / "one", event="workflow_dispatch", services="hardcharger")
    assert _running(only) == {"hardcharger"}
    everything = _selection(tmp_path / "all", event="workflow_dispatch", services="all")
    assert {"gizmosql", "hardcharger"} <= _running(everything)
    assert "gizmosql" in _triggers(_load_workflow())["workflow_dispatch"]["inputs"]["services"]["description"]
