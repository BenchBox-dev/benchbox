from __future__ import annotations

import os
import re
import subprocess
import sys
from functools import cache
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.utilities.posix_shell import run_posix_shell, skip_without_posix_shell

pytestmark = [pytest.mark.unit, pytest.mark.fast]

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "docker-integration.yml"


@cache
def _load_workflow() -> dict[str, Any]:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _triggers(workflow: dict[str, Any]) -> dict[str, Any]:
    triggers = workflow.get("on", workflow.get(True))
    assert triggers is not None, "workflow has no `on:` block"
    return triggers


def test_workflow_exists_and_scheduled_nightly() -> None:
    assert WORKFLOW.exists()
    triggers = _triggers(_load_workflow())
    assert "schedule" in triggers, "docker-integration.yml must run on a schedule"
    assert "workflow_dispatch" in triggers, "docker-integration.yml must allow manual runs"


def test_all_service_jobs_including_postgres17_and_schedule_report_are_present() -> None:
    workflow = _load_workflow()
    jobs = workflow["jobs"]
    assert {"postgres", "postgres17", "clickhouse", "trino", "report"} <= set(jobs)
    assert "github.event_name == 'schedule'" in jobs["report"]["if"]
    assert jobs["report"]["permissions"] == {"actions": "read", "contents": "read", "issues": "write"}
    assert jobs["mirror-postgres17"]["with"]["images"] == '["postgres17"]'
    assert "mirror-postgres17" in jobs["postgres17"]["needs"]
    ci_workflow = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    nightly_workflow = yaml.safe_load(
        (REPO_ROOT / ".github" / "workflows" / "nightly-v2.yml").read_text(encoding="utf-8")
    )
    expected_pg17 = ci_workflow["jobs"]["sql-execution-evidence"]["services"]["postgres"]["image"]
    assert expected_pg17 == nightly_workflow["jobs"]["sql-execution-gate-obt"]["services"]["postgres"]["image"]
    assert re.fullmatch(r"ghcr\.io/benchbox-dev/postgres:17@sha256:[0-9a-f]{64}", expected_pg17)
    assert jobs["postgres17"]["env"]["POSTGRES_IMAGE"] == expected_pg17


def test_dispatch_input_validated_with_exact_tokens() -> None:
    workflow = _load_workflow()
    assert "validate-input" in workflow["jobs"]
    validate = workflow["jobs"]["validate-input"]
    outputs = validate.get("outputs", {})
    assert set(outputs) >= {"run_postgres", "run_clickhouse", "run_trino"}
    validate_text = "\n".join(str(s.get("run", "")) for s in validate["steps"])
    assert "Unknown service" in validate_text
    for job_name, flag in (
        ("postgres", "run_postgres"),
        ("clickhouse", "run_clickhouse"),
        ("trino", "run_trino"),
    ):
        job = workflow["jobs"][job_name]
        assert flag in job.get("if", ""), f"{job_name} must gate on {flag}"


def test_clickhouse_fixture_matches_compose_password() -> None:
    fixture = (REPO_ROOT / "tests" / "integration" / "platforms" / "test_clickhouse_live.py").read_text(
        encoding="utf-8"
    )
    assert 'password="benchbox"' in fixture


def test_each_job_uses_own_compose_stack_and_guards_skips() -> None:
    workflow = _load_workflow()
    expected = {
        "postgres": ("docker/postgresql/docker-compose.yml", "live_postgresql"),
        "postgres17": ("docker/postgresql/docker-compose.yml", "live_postgresql"),
        "clickhouse": ("docker/clickhouse/docker-compose.yml", "live_clickhouse"),
        "trino": ("docker/trino/docker-compose.yml", "live_trino"),
    }
    for job_name, (compose, marker) in expected.items():
        steps = workflow["jobs"][job_name]["steps"]
        text = "\n".join(str(s.get("run", "")) for s in steps)
        assert compose in text, f"{job_name} must bring up {compose}"
        assert marker in text, f"{job_name} must run the {marker} suite"
        assert "no passing tests" in text, f"{job_name} must fail on all-skipped runs"


def test_postgres_job_selects_the_stream_session_isolation_tests() -> None:
    steps = _load_workflow()["jobs"]["postgres"]["steps"]
    text = "\n".join(str(s.get("run", "")) for s in steps)
    node_id = (
        "tests/integration/test_throughput_session_isolation.py::TestPostgreSQLIndependentConnectionIsolatesSessions"
    )
    assert node_id in text
    assert "tests/integration/platforms/test_postgresql_live.py" in text
    assert '-m "live_postgresql"' in text
    assert "--deselect" not in text


@pytest.mark.parametrize(
    ("service", "compose_path", "image_variable"),
    [
        ("clickhouse", "docker/clickhouse/docker-compose.yml", "CLICKHOUSE_IMAGE"),
        ("trino", "docker/trino/docker-compose.yml", "TRINO_IMAGE"),
    ],
)
def test_ci_mirror_refs_match_compose_default_digests(service: str, compose_path: str, image_variable: str) -> None:
    compose = yaml.safe_load((REPO_ROOT / compose_path).read_text(encoding="utf-8"))
    image = compose["services"][service]["image"]
    prefix = "${" + image_variable + ":-"
    assert image.startswith(prefix) and image.endswith("}")
    upstream_image = image[len(prefix) : -1]
    tag_and_digest = upstream_image.rsplit("/", 1)[-1].partition(":")[2]
    expected = f"ghcr.io/benchbox-dev/{service}:{tag_and_digest}"
    integration = _load_workflow()
    assert "@sha256:" in tag_and_digest
    assert integration["jobs"][service]["env"][image_variable] == expected
    if service == "clickhouse":
        measurement = yaml.safe_load(
            (REPO_ROOT / ".github" / "workflows" / "measurement.yml").read_text(encoding="utf-8")
        )
        assert measurement["env"][image_variable] == expected


PLAN_CAPTURE_CLASSES = {
    "chdb": "TestLiveChdbQueryPlanCapture",
    "clickhouse": "TestLiveClickHouseQueryPlanCapture",
    "trino": "TestLiveTrinoQueryPlanCapture",
    "presto": "TestLivePrestoQueryPlanCapture",
}


def _plan_capture_step(workflow: dict[str, Any], service: str) -> dict[str, Any]:
    job = workflow["jobs"]["clickhouse" if service == "chdb" else service]
    return next(step for step in job["steps"] if PLAN_CAPTURE_CLASSES[service] in str(step.get("run", "")))


@pytest.mark.parametrize("service", ["trino", "presto"])
def test_presto_family_jobs_run_live_plan_capture_tests(service: str) -> None:
    workflow = _load_workflow()
    assert "benchbox/core/query_plans/parsers/presto_trino.py" in _triggers(workflow)["pull_request"]["paths"]
    plan_step = _plan_capture_step(workflow, service)
    compose = yaml.safe_load((REPO_ROOT / "docker" / service / "docker-compose.yml").read_text(encoding="utf-8"))
    port = plan_step["env"][f"{service.upper()}_PORT"]
    assert any(f":-{port}}}:8080" in mapping for mapping in compose["services"][service]["ports"])
    assert "-n 0" in plan_step["run"]


def test_clickhouse_job_runs_live_plan_capture_tests() -> None:
    workflow = _load_workflow()
    triggers = _triggers(workflow)
    assert {
        "benchbox/core/query_plans/parsers/clickhouse.py",
        "tests/integration/_live_plan_shapes.py",
        "tests/integration/test_plan_capture_synthetic_parsers_live.py",
    } <= set(triggers["pull_request"]["paths"])
    plan_step = _plan_capture_step(workflow, "clickhouse")
    assert plan_step["env"]["CLICKHOUSE_HOST"] == "localhost"
    assert plan_step["env"]["CLICKHOUSE_PORT"] == "9000"
    assert plan_step["env"]["CLICKHOUSE_PASSWORD"] == "benchbox"
    embedded = _plan_capture_step(workflow, "chdb")
    assert embedded["env"]["CHDB_LIVE"] == "1"
    assert "-n 0" in embedded["run"]
    steps = workflow["jobs"]["clickhouse"]["steps"]
    startup = next(step for step in steps if "docker/clickhouse/docker-compose.yml up" in step.get("run", ""))
    assert steps.index(embedded) < steps.index(startup) < steps.index(plan_step)


@pytest.mark.parametrize("service", sorted(PLAN_CAPTURE_CLASSES.keys() - {"chdb"}))
@pytest.mark.parametrize(
    ("pytest_summary", "pytest_exit", "step_exit"),
    [
        ("8 passed in 3.10s", 0, 0),
        ("8 skipped in 0.20s", 0, 1),
        ("1 failed, 7 passed in 3.10s", 1, 1),
    ],
)
def test_plan_capture_step_fails_unless_a_live_test_passes(
    tmp_path: Path, service: str, pytest_summary: str, pytest_exit: int, step_exit: int
) -> None:
    _run_plan_capture_step(tmp_path, service, pytest_summary, pytest_exit, step_exit)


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


def _run_plan_capture_step(tmp_path: Path, service: str, output: str, pytest_exit: int, step_exit: int) -> None:
    skip_without_posix_shell()
    shim = tmp_path / "bin" / "uv"
    shim.parent.mkdir()
    redirect = 'for arg; do case "$arg" in --junitxml=*) exec > "${arg#--junitxml=}" ;; esac; done'
    shim.write_text(f"#!/bin/sh\n{redirect}\necho '{output}'\nexit {pytest_exit}\n", encoding="utf-8", newline="\n")
    shim.chmod(0o755)
    step_script = re.sub(
        r"/tmp/\w+_plan_capture_output\.txt",
        lambda _: str(tmp_path / "output.txt"),
        _plan_capture_step(_load_workflow(), service)["run"],
    )
    script = 'set -e\nuv() { /bin/sh "$TEST_UV" "$@"; }\npython3() { "$TEST_PYTHON" "$@"; }\n' + step_script

    result = run_posix_shell(
        script,
        env={
            "PATH": "/usr/bin:/bin",
            "TEST_UV": shim.as_posix(),
            "TEST_PYTHON": Path(sys.executable).as_posix(),
            **{key: os.environ[key] for key in ("SYSTEMROOT", "TEMP", "TMP") if key in os.environ},
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )

    assert result.returncode == step_exit, result.stdout + result.stderr


def test_postgres_job_pulls_the_ghcr_mirror_at_the_compose_digest() -> None:
    compose = yaml.safe_load((REPO_ROOT / "docker/postgresql/docker-compose.yml").read_text(encoding="utf-8"))
    default_image = compose["services"]["postgresql"]["image"][len("${POSTGRES_IMAGE:-") : -1]
    tag_and_digest = default_image.rsplit("/", 1)[-1].partition(":")[2]
    jobs = _load_workflow()["jobs"]
    postgres = jobs["postgres"]
    assert "@sha256:" in tag_and_digest
    assert postgres["env"]["POSTGRES_IMAGE"] == f"ghcr.io/benchbox-dev/postgres:{tag_and_digest}"
    assert "mirror-postgres" in postgres["needs"]
    assert postgres["permissions"]["packages"] == "read"
    assert jobs["mirror-postgres"]["with"]["images"] == '["postgres"]'
    steps = [step.get("name") for step in postgres["steps"]]
    assert steps.index("Authenticate to GHCR") < steps.index("Bring up PostgreSQL compose stack")


POSTGRES_IMAGE_REFERENCE = re.compile(
    r"^\s*image:\s*(?P<ref>\S*(?:postgres|pgduckdb|pg_mooncake|timescaledb)\S*)\s*$", re.MULTILINE | re.IGNORECASE
)


def _postgres_image_references() -> list[tuple[str, str]]:
    files = [
        *(REPO_ROOT / ".github" / "workflows").glob("*.yml"),
        *(REPO_ROOT / "docker").rglob("docker-compose*.y*ml"),
    ]
    return [
        (path.relative_to(REPO_ROOT).as_posix(), match.group("ref"))
        for path in sorted(files)
        for match in POSTGRES_IMAGE_REFERENCE.finditer(path.read_text(encoding="utf-8"))
    ]


def test_every_postgres_image_reference_is_pinned_by_sha256() -> None:
    references = _postgres_image_references()
    assert {path for path, _ in references} >= {
        ".github/workflows/nightly-v2.yml",
        "docker/postgresql/docker-compose.yml",
        "docker/postgres-extensions/docker-compose.yml",
        "docker/postgres-extensions/docker-compose.timescaledb.yaml",
    }
    unpinned = [(path, ref) for path, ref in references if not re.search(r"@sha256:[0-9a-f]{64}\b", ref)]
    assert not unpinned


def test_compose_workflows_do_not_pull_postgres_from_the_public_registry() -> None:
    text = (REPO_ROOT / ".github" / "workflows" / "docker-integration.yml").read_text(encoding="utf-8")
    assert "POSTGRES_IMAGE: ghcr.io/benchbox-dev/postgres:" in text


def test_compose_files_referenced_exist() -> None:
    for compose in (
        "docker/postgresql/docker-compose.yml",
        "docker/clickhouse/docker-compose.yml",
        "docker/trino/docker-compose.yml",
    ):
        assert (REPO_ROOT / compose).exists(), f"missing {compose}"


def test_singlestore_job_runs_live_marker_against_pinned_compose_image() -> None:
    workflow = _load_workflow()
    job = workflow["jobs"]["singlestore"]
    assert "run_singlestore" in job["if"]
    assert job["permissions"] == {"contents": "read"}
    text = "\n".join(str(step.get("run", "")) for step in job["steps"])
    assert "docker/singlestore/docker-compose.yml" in text
    assert "up -d --wait" in text
    assert '-m "live_singlestore"' in text
    assert "tests/integration/platforms/test_singlestore_tpcds_maintenance_live.py" in text
    assert "tests/integration/platforms/test_singlestore_decimal_load_live.py" in text
    assert "uv sync --group dev --extra singlestore" in text
    assert "no passing tests" in text
    teardown = job["steps"][-1]
    assert teardown["if"] == "always()"
    assert "down -v" in teardown["run"]
    compose = yaml.safe_load((REPO_ROOT / "docker/singlestore/docker-compose.yml").read_text(encoding="utf-8"))
    default_image = compose["services"]["singlestore"]["image"]
    assert default_image.startswith("${SINGLESTORE_IMAGE:-") and default_image.endswith("}")
    pinned = job["env"]["SINGLESTORE_IMAGE"]
    assert re.fullmatch(r"ghcr\.io/singlestore-labs/singlestoredb-dev:[\w.-]+@sha256:[0-9a-f]{64}", pinned)


def test_presto_job_pulls_the_ghcr_mirror_at_the_compose_digest() -> None:
    compose = yaml.safe_load((REPO_ROOT / "docker/presto/docker-compose.yml").read_text(encoding="utf-8"))
    image = compose["services"]["presto"]["image"]
    assert image.startswith("${PRESTO_IMAGE:-") and image.endswith("}")
    tag_and_digest = image[len("${PRESTO_IMAGE:-") : -1].rsplit("/", 1)[-1].partition(":")[2]
    assert "@sha256:" in tag_and_digest
    workflow = _load_workflow()
    assert workflow["jobs"]["presto"]["env"]["PRESTO_IMAGE"] == f"ghcr.io/benchbox-dev/presto:{tag_and_digest}"
    assert workflow["jobs"]["mirror-presto"]["with"] == {"images": '["presto"]'}
    assert "run_presto" in workflow["jobs"]["presto"]["if"]
    steps = "\n".join(str(s.get("run", "")) for s in workflow["jobs"]["presto"]["steps"])
    assert "docker/presto/docker-compose.yml up -d --wait" in steps and "live_presto" in steps


def test_pull_request_trigger_is_path_filtered_and_selects_only_new_jobs() -> None:
    workflow = _load_workflow()
    triggers = _triggers(workflow)
    paths = triggers["pull_request"]["paths"]
    assert {
        "benchbox/platforms/singlestore.py",
        "docker/singlestore/**",
        "tests/integration/platforms/test_singlestore_live.py",
        "tests/integration/platforms/test_singlestore_decimal_load_live.py",
        "benchbox/core/tpcds/maintenance_functions.py",
        "benchbox/core/tpcds/maintenance_test.py",
        "benchbox/core/write_primitives/catalog/operations.yaml",
        ".github/workflows/docker-integration.yml",
        "docker/firebolt/**",
        "benchbox/platforms/firebolt.py",
        "tests/integration/platforms/test_firebolt_core_live.py",
        "tests/integration/platforms/test_firebolt_core_native_load_live.py",
    } <= set(paths)
    assert workflow["permissions"] == {"contents": "read"}
    select = next(step for step in workflow["jobs"]["validate-input"]["steps"] if step.get("id") == "select")
    assert "PULL_REQUEST_SERVICES=(clickhouse trino presto singlestore firebolt cedardb)" in select["run"]
    assert {
        "docker/trino/**",
        "docker/presto/**",
        "docker/clickhouse/**",
        "benchbox/platforms/presto_trino_adapter_base.py",
        "benchbox/platforms/clickhouse/**",
        "benchbox/platforms/base/data_loading.py",
    } <= set(paths)
    assert "singlestore" in triggers["workflow_dispatch"]["inputs"]["services"]["description"]
    outputs = workflow["jobs"]["validate-input"]["outputs"]
    assert "run_singlestore" in outputs
    assert "run_firebolt" in outputs


def test_firebolt_job_runs_native_load_verification_against_pinned_image() -> None:
    workflow = _load_workflow()
    job = workflow["jobs"]["firebolt"]
    assert "run_firebolt" in job["if"]
    assert job["timeout-minutes"] >= 45
    text = "\n".join(str(step.get("run", "")) + str(step.get("uses", "")) for step in job["steps"])
    assert "docker/firebolt/docker-compose.yml" in text
    assert "tests/integration/platforms/test_firebolt_core_native_load_live.py" in text
    assert '-m "live_firebolt_core"' in text
    assert "actions/upload-artifact@" in text
    compose = yaml.safe_load((REPO_ROOT / "docker/firebolt/docker-compose.yml").read_text(encoding="utf-8"))
    default_image = compose["services"]["firebolt"]["image"]
    assert default_image.startswith("${FIREBOLT_IMAGE:-") and default_image.endswith("}")
    assert re.fullmatch(r"ghcr\.io/firebolt-db/firebolt-core:[\w.-]+@sha256:[0-9a-f]{64}", job["env"]["FIREBOLT_IMAGE"])
    select = next(step for step in workflow["jobs"]["validate-input"]["steps"] if step.get("id") == "select")
    assert "firebolt" in select["run"]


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


def _commit_changes(repo: Path, files: dict[str, str], project: str) -> None:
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
    project: str = PYPROJECT,
) -> dict[str, str]:
    skip_without_posix_shell()
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    if files is not None:
        _commit_changes(repo, files, project)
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
    tmp_path: Path, files: dict[str, str], expected: set[str]
) -> None:
    assert _running(_selection(tmp_path, files)) == expected


def test_live_selection_tracks_transitive_chdb_dependencies_of_dev(tmp_path: Path) -> None:
    include = '    {include-group = "embedded"},'
    original = PYPROJECT.replace('    "chdb>=4.5.0",', include)
    original += 'embedded = [{include-group = "chdb_local"}]\nchdb-local = ["chdb>=4.5.0"]\n'
    changed = original.replace(include, "")
    assert _running(_selection(tmp_path, {"pyproject.toml": changed}, project=original)) == {"clickhouse"}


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


@pytest.mark.parametrize(
    ("job_name", "marker", "test_file"),
    [
        ("gizmosql", "live_gizmosql", "tests/integration/platforms/test_gizmosql_live.py"),
        (
            "hardcharger",
            "live_hardcharger and not live_hardcharger_cluster",
            "tests/integration/platforms/test_hardcharger_live.py",
        ),
        ("hardcharger", "live_hardcharger_cluster", "tests/integration/platforms/test_hardcharger_live.py"),
    ],
)
def test_live_platform_jobs_run_their_marker_and_fail_when_tests_skip(
    tmp_path: Path, job_name: str, marker: str, test_file: str
) -> None:
    skip_without_posix_shell()
    job = _load_workflow()["jobs"][job_name]
    assert f"run_{job_name}" in job["if"]
    assert (REPO_ROOT / test_file).exists()
    step = next(step for step in job["steps"] if f'-m "{marker}"' in str(step.get("run", "")))
    assert f"tests/integration/platforms/test_{job_name}*live*.py" in step["run"]
    assert job_name in _load_workflow()["jobs"]["report"]["needs"]
    if job_name == "hardcharger":
        assert job["env"]["BENCHBOX_REQUIRE_LIVE_HARDCHARGER"] == "1"
    output_path = re.search(r"tee (/tmp/\S+\.txt)", step["run"])[1]

    def outcome(summary: str, pytest_exit: int) -> int:
        shim = tmp_path / summary.replace(" ", "_") / "bin" / "uv"
        shim.parent.mkdir(parents=True)
        shim.write_text(f"#!/bin/sh\necho '{summary}'\nexit {pytest_exit}\n", encoding="utf-8")
        shim.chmod(0o755)
        script = step["run"].replace(output_path, str(shim.parent / "output.txt"))
        return run_posix_shell(
            f"set -e\n{script}",
            env={"PATH": f"{shim.parent}:/usr/bin:/bin"},
            capture_output=True,
            text=True,
            check=False,
        ).returncode

    assert outcome("12 passed in 3.1s", 0) == 0
    assert outcome("11 passed, 1 skipped in 3.1s", 0) == 1
    assert outcome("12 skipped in 0.2s", 0) == 1
    assert outcome("1 failed, 11 passed in 3.1s", 1) == 1
