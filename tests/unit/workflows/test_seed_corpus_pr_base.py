from __future__ import annotations

import hashlib
import importlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

import scripts.check_make_targets as make_targets
from benchbox.core.results.anonymization import public_pseudonym_salt_path
from benchbox.core.tpcdi.ci_cells import admitted_ci_cells, seed_matrix
from benchbox.validation.bundle import _manifest_declares_internal_source
from tests.unit.scripts.test_verify_seed_intake import FIXTURE as SEED_PRIMARY, current_plans

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "seed-corpus.yml"

SEED_TEST_SALT = "seed-test-salt"

RELEASE_HEAD_RE = re.compile(r"^v[0-9]+\.[0-9]+\.[0-9]+(-[A-Za-z0-9.+-]+)?$")


def _create_pr_steps() -> dict[str, str]:
    workflow = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["create-pr"]["steps"]
    return {step["name"]: step.get("run", "") for step in steps if "name" in step}


def _rendered_head_branch(commit_script: str) -> str:
    match = re.search(r'BRANCH="([^"]+)"', commit_script)
    assert match is not None, "could not find the BRANCH= assignment in the commit step"
    branch = match.group(1)
    branch = branch.replace("${{ github.run_number }}", "123")
    return branch.replace("${DATE}", "20260710")


def _workflow() -> dict[str, Any]:
    return yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))


def _triggers(workflow: dict[str, Any]) -> dict[str, Any]:
    on = workflow.get("on", workflow.get(True))
    assert on is not None, "seed-corpus.yml has no `on:` block"
    return on


def test_seed_corpus_is_scheduled_monthly_and_still_dispatchable() -> None:
    on = _triggers(_workflow())
    crons = [entry["cron"] for entry in on["schedule"]]
    assert "0 7 1 * *" in crons
    assert "workflow_dispatch" in on


def test_schedule_runs_the_full_matrix() -> None:
    selected = _workflow()["jobs"]["generate-seed-corpus"]["env"]["SELECTED"]
    assert "github.event_name == 'schedule'" in selected


def test_supported_matrix_has_at_least_three_local_identities_per_ranked_cohort() -> None:
    entries = _workflow()["jobs"]["generate-seed-corpus"]["strategy"]["matrix"]["include"]
    cohorts: dict[tuple[str, str], set[str]] = {}
    cells = set()
    for entry in entries:
        assert "cloud" not in entry["platform"]
        assert set(entry["extras"].replace("--extra", " ").split()) <= {
            "duckdb",
            "datafusion",
            "polars",
            "clickhouse-local",
            "postgresql",
            "trino",
            "table-formats",
        }
        cohorts.setdefault((entry["benchmark"], entry["scale_factor"]), set()).add(entry["platform"])
        cells.add((entry["benchmark"], entry["platform"], entry["scale_factor"]))

    assert cohorts == {
        ("tpch", "0.01"): {"duckdb", "datafusion", "polars-df", "trino"},
        ("tpch", "0.1"): {"duckdb", "datafusion", "polars-df"},
        ("tpch", "1.0"): {"duckdb", "clickhouse-local", "cedardb"},
        ("tpcds", "1"): {"duckdb", "clickhouse-local", "cedardb"},
        ("ssb", "0.01"): {"duckdb", "datafusion", "polars-df", "trino"},
        ("ssb", "0.1"): {"duckdb", "datafusion", "polars-df"},
    }
    assert all(len(platforms) >= 3 for platforms in cohorts.values())
    assert len(entries) == len(cells) == 20


def test_tpcdi_cells_run_the_gated_workload() -> None:
    from benchbox.cli.platform_hooks import PlatformHookRegistry
    from benchbox.core.tpcdi.run_gate import tpcdi_refusal

    jobs = _workflow()["jobs"]
    static = jobs["generate-seed-corpus"]["strategy"]["matrix"]["include"]
    assert not [entry for entry in static if entry["benchmark"] == "tpcdi"]
    job = jobs["seed-tpcdi"]
    assert job["strategy"]["matrix"]["include"] == "${{ fromJSON(needs.tpcdi-cells.outputs.matrix) }}"
    assert job["timeout-minutes"] == "${{ matrix.timeout_minutes }}"
    assert jobs["create-pr"]["needs"] == ["generate-seed-corpus", "tpcdi-cells", "seed-tpcdi"]
    assert not [step for step in job["steps"] if "setup-java" in step.get("uses", "")]
    (run,) = [step for step in job["steps"] if step.get("name") == "Run benchmark"]
    assert "--phases generate,load,power" in run["run"]
    assert "--ignore-memory-warnings" in run["run"]
    assert "compare_cross_engine.py --seed-options" in run["run"]
    for cell in seed_matrix(admitted_ci_cells()):
        mode = cell["mode"] or None
        assert (
            tpcdi_refusal(platform=cell["platform"], mode=mode, phases=["generate", "load", "power"], official=False)
            is None
        )
        assert "platform_options" not in cell


@pytest.mark.parametrize(
    ("statuses", "expected"),
    [([], 1), (["ssb--duckdb--sf1.txt"], 1), (["tpcdi--postgresql--sf3.txt"], 0)],
)
def test_run_fails_when_requested_tpcdi_cells_did_not_run(tmp_path: Path, statuses: list[str], expected: int) -> None:
    job = _workflow()["jobs"]["require-tpcdi-cells"]
    assert job["needs"] == ["seed-tpcdi", "create-pr"]
    assert job["if"].startswith("always() && ")
    assert "github.event.inputs.benchmark == 'tpcdi'" in job["if"]
    assert "github.event.inputs.benchmark == ''" in job["if"]
    assert " / " not in job["name"]
    (tmp_path / "seed-status").mkdir()
    for name in statuses:
        (tmp_path / "seed-status" / name).write_text("cell\teligible\n", encoding="utf-8")

    script = {step["name"]: step["run"] for step in job["steps"] if "run" in step}["Fail when no TPC-DI cell ran"]
    result = subprocess.run(["bash", "-euo", "pipefail", "-c", script], cwd=tmp_path, check=False)

    assert result.returncode == expected


def _stage_bundle(
    tmp_path: Path,
    payload: dict[str, Any],
    companions: tuple[str, ...] = (),
    salt: str | None = SEED_TEST_SALT,
    companion_payloads: dict[str, Any] | None = None,
    producer: str | None = None,
) -> tuple[subprocess.CompletedProcess[str], Path]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    result_file = tmp_path / "bundle.json"
    result_file.write_text(json.dumps(payload), encoding="utf-8")
    for suffix in companions:
        content = (companion_payloads or {}).get(suffix, {})
        Path(f"{result_file.with_suffix('')}{suffix}").write_text(json.dumps(content), encoding="utf-8")
    destination = tmp_path / "staged"
    output_file = tmp_path / "github-output"
    environment = {key: value for key, value in os.environ.items() if key != "BENCHBOX_MACHINE_ID_SALT"} | {
        "GITHUB_OUTPUT": str(output_file),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "step-summary.md"),
        "SEED_CELL": "ssb / duckdb / sf0.01",
        "SEED_STATUS_FILE": str(tmp_path / "seed-status.txt"),
    }
    if salt is not None:
        environment["BENCHBOX_MACHINE_ID_SALT"] = salt
    process = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "stage_seed_corpus_bundle.py"),
            *(["--producer", producer] if producer is not None else []),
            str(result_file),
            str(destination),
        ],
        check=False,
        capture_output=True,
        text=True,
        env=environment,
    )
    return process, destination


@pytest.mark.parametrize("broken", [False, True])
def test_staging_refuses_a_cell_whose_plans_intake_would_refuse(tmp_path: Path, broken: bool) -> None:
    primary = json.loads(SEED_PRIMARY.read_bytes())
    plans = current_plans()
    if broken:
        next(iter(plans["queries"].values()))["plan"]["logical_root"]["operator_id"] = ""

    process, destination = _stage_bundle(
        tmp_path, primary, (".plans.json",), companion_payloads={".plans.json": plans}, producer="ci"
    )

    status = (tmp_path / "seed-status.txt").read_text(encoding="utf-8")
    assert process.returncode == int(broken), process.stderr
    assert f"eligible={str(not broken).lower()}" in (tmp_path / "github-output").read_text(encoding="utf-8")
    assert ("plans_refused: bundle.plans.json" in status) is broken
    assert (destination / "bundle.plans.json").is_file() is not broken


def test_seed_workflow_never_stages_uncertain_bundles(tmp_path: Path) -> None:
    uncertain_payloads = [
        {"summary": {"validation": "uncertain"}},
        {"summary": {"validation": "passed"}, "execution": {"translation": "fallback"}, "queries": []},
    ]
    for index, payload in enumerate(uncertain_payloads):
        process, destination = _stage_bundle(tmp_path / str(index), payload)
        assert process.returncode == 0, process.stderr
        assert "eligible=false" in (tmp_path / str(index) / "github-output").read_text(encoding="utf-8")
        assert "validation_not_clean" in (tmp_path / str(index) / "seed-status.txt").read_text(encoding="utf-8")
        assert not destination.exists()

    workflow = _workflow()
    steps = workflow["jobs"]["generate-seed-corpus"]["steps"]
    stage = next(step for step in steps if step.get("name") == "Stage bundle in a fresh temp directory")
    upload = next(step for step in steps if step.get("name") == "Upload bundle artifact")
    assert "scripts/stage_seed_corpus_bundle.py" in stage["run"]
    assert upload["if"] == "env.SELECTED == 'true' && steps.stage.outputs.eligible == 'true'"


def test_an_ineligible_seed_cell_warns_in_an_annotation_and_the_job_summary(tmp_path: Path) -> None:
    process, destination = _stage_bundle(tmp_path, {"summary": {"validation": "not_validated"}})

    assert process.returncode == 0, process.stderr
    assert not destination.exists()
    annotations = [line for line in process.stdout.splitlines() if line.startswith("::warning ")]
    assert len(annotations) == 1
    assert "ssb / duckdb / sf0.01" in annotations[0]
    assert "validation_not_clean" in annotations[0]
    assert (tmp_path / "step-summary.md").read_text(encoding="utf-8").splitlines() == [
        "- Seed cell `ssb / duckdb / sf0.01` was not staged: `validation_not_clean`"
    ]


def test_a_staged_seed_cell_writes_no_warning(tmp_path: Path) -> None:
    process, _ = _stage_bundle(tmp_path, _clean_payload())

    assert process.returncode == 0, process.stderr
    assert "::warning" not in process.stdout
    assert not (tmp_path / "step-summary.md").exists()


def _clean_payload() -> dict[str, Any]:
    return {
        "benchmark": {"id": "ssb", "scale_factor": 1.0},
        "phases": {},
        "summary": {"validation": "passed", "queries": {"total": 2}},
        "execution": {"translation": "success"},
        "environment": {"hostname": "seed-runner.internal"},
        "queries": [
            {"id": "1", "ms": 12.0, "run_type": "measurement", "status": "SUCCESS"},
            {"id": "2", "ms": 15.0, "run_type": "measurement", "status": "SUCCESS"},
        ],
        "export": {"tool": "benchbox", "anonymized": False},
    }


def test_seed_workflow_stages_clean_bundles_anonymized(tmp_path: Path) -> None:
    process, destination = _stage_bundle(tmp_path, _clean_payload(), (".plans.json", ".tuning.json"))

    assert process.returncode == 0, process.stderr
    assert "eligible=true" in (tmp_path / "github-output").read_text(encoding="utf-8")
    assert "eligible" in (tmp_path / "seed-status.txt").read_text(encoding="utf-8")
    staged = json.loads((destination / "bundle.json").read_text(encoding="utf-8"))
    assert staged["export"] == {"tool": "benchbox", "anonymized": True}
    assert staged["environment"]["hostname"] != "seed-runner.internal"
    assert staged["queries"] == _clean_payload()["queries"]
    assert (destination / "bundle.plans.json").is_file()
    assert (destination / "bundle.tuning.json").is_file()

    sys.path.insert(0, str(REPO_ROOT / "results-data"))
    try:
        validate_corpus = importlib.import_module("validate_corpus")
    finally:
        sys.path.remove(str(REPO_ROOT / "results-data"))
    assert validate_corpus.unanonymized_bundle_errors([destination / "bundle.json"]) == []


def _tuned_clickhouse_local_payload() -> dict[str, Any]:
    from benchbox.core.tuning.applied_ledger import PHASE_DDL, AppliedTuningLedger

    ledger = AppliedTuningLedger()
    for table in ("store_sales", "web_sales"):
        ledger.record(
            f"CREATE TABLE {table} (ss_item_sk Int64, ss_sold_date_sk Int64) "
            "ENGINE = MergeTree() ORDER BY (ss_sold_date_sk, ss_item_sk)",
            PHASE_DDL,
        )
    payload = _clean_payload()
    payload["platform"] = {
        "name": "clickhouse-local",
        "tuning": {"applied": ledger.to_payload(status="applied_unverified")},
    }
    return payload


def test_seed_staging_redacts_applied_tuning_statements(tmp_path: Path) -> None:
    payload = _tuned_clickhouse_local_payload()
    assert all("statement" in entry for entry in payload["platform"]["tuning"]["applied"]["statements"])

    process, destination = _stage_bundle(tmp_path, payload)

    assert process.returncode == 0, process.stderr
    staged_text = (destination / "bundle.json").read_text(encoding="utf-8")
    assert "MergeTree" not in staged_text
    statements = json.loads(staged_text)["platform"]["tuning"]["applied"]["statements"]
    assert len(statements) == 2
    assert all(entry["statement_redacted"] is True and "statement" not in entry for entry in statements)

    sys.path.insert(0, str(REPO_ROOT / "results-data"))
    try:
        validate_corpus = importlib.import_module("validate_corpus")
    finally:
        sys.path.remove(str(REPO_ROOT / "results-data"))
    assert validate_corpus.unanonymized_bundle_errors([destination / "bundle.json"]) == []


def test_seed_pseudonyms_follow_the_salt(tmp_path: Path) -> None:
    first, first_destination = _stage_bundle(tmp_path / "first", _clean_payload())
    again, again_destination = _stage_bundle(tmp_path / "again", _clean_payload())
    other, other_destination = _stage_bundle(tmp_path / "other", _clean_payload(), salt="another-salt")
    assert first.returncode == again.returncode == other.returncode == 0

    def hostname(destination: Path) -> str:
        return json.loads((destination / "bundle.json").read_text(encoding="utf-8"))["environment"]["hostname"]

    assert hostname(first_destination) == hostname(again_destination)
    assert hostname(first_destination) != hostname(other_destination)


def test_seed_staging_fails_closed_without_the_salt(tmp_path: Path) -> None:
    process, destination = _stage_bundle(tmp_path, _clean_payload(), salt=None)

    assert process.returncode != 0
    assert "BENCHBOX_MACHINE_ID_SALT" in process.stderr
    assert str(public_pseudonym_salt_path()) in process.stderr
    assert (tmp_path / "github-output").read_text(encoding="utf-8") == "eligible=false\n"
    assert "\tstaging_failed: " in (tmp_path / "seed-status.txt").read_text(encoding="utf-8")
    assert not destination.exists()
    assert not public_pseudonym_salt_path().exists()
    assert not public_pseudonym_salt_path().parent.exists()


def test_seed_staging_uses_an_existing_salt_file_without_env(tmp_path: Path) -> None:
    salt_path = public_pseudonym_salt_path()
    salt_path.parent.mkdir(parents=True)
    salt_path.write_text("seed-file-salt", encoding="utf-8")
    from_file, from_file_destination = _stage_bundle(tmp_path / "file", _clean_payload(), salt=None)
    from_env, from_env_destination = _stage_bundle(tmp_path / "env", _clean_payload(), salt="seed-file-salt")

    assert from_file.returncode == from_env.returncode == 0, from_file.stderr
    assert (from_file_destination / "bundle.json").read_bytes() == (from_env_destination / "bundle.json").read_bytes()
    assert salt_path.read_text(encoding="utf-8") == "seed-file-salt"
    assert str(salt_path) in from_file.stderr
    assert "salt file" not in from_env.stderr


def test_seed_staging_anonymizes_plans_companions(tmp_path: Path) -> None:
    plans = {"queries": {"1": {"plan": {"source": "/home/runner/work/data/lineitem.parquet"}}}}
    process, destination = _stage_bundle(
        tmp_path, _clean_payload(), (".plans.json",), companion_payloads={".plans.json": plans}
    )

    assert process.returncode == 0, process.stderr
    staged = (destination / "bundle.plans.json").read_text(encoding="utf-8")
    assert "/home/runner" not in staged
    assert "lineitem.parquet" not in staged


def _captured_plans() -> dict[str, Any]:
    return {
        "queries": {
            "Q1#0:power": {
                "plan": {
                    "raw_explain_output": "SEQ_SCAN /Users/maintainer/data/lineitem.parquet",
                    "logical_root": {
                        "physical_operator": {"platform_metadata": {"estimated_cardinality": 6000, "file": "x"}},
                        "children": [],
                    },
                }
            }
        }
    }


def test_seed_staging_sanitizes_captured_plans_instead_of_refusing(tmp_path: Path) -> None:
    process, destination = _stage_bundle(
        tmp_path, _clean_payload(), (".plans.json",), companion_payloads={".plans.json": _captured_plans()}
    )

    assert process.returncode == 0, process.stderr
    assert "eligible=true" in (tmp_path / "github-output").read_text(encoding="utf-8")
    staged = json.loads((destination / "bundle.plans.json").read_text(encoding="utf-8"))
    assert list(staged["queries"]) == ["Q1#0:power"]
    plan = staged["queries"]["Q1#0:power"]["plan"]
    assert "raw_explain_output" not in plan
    assert "platform_metadata" not in (destination / "bundle.plans.json").read_text(encoding="utf-8")
    assert "/Users/maintainer" not in (destination / "bundle.plans.json").read_text(encoding="utf-8")


def test_seed_staging_records_sanitized_plans_hash_in_internal_manifest(tmp_path: Path) -> None:
    process, destination = _stage_bundle(
        tmp_path,
        _local_run_payload(),
        (".plans.json",),
        companion_payloads={".plans.json": _captured_plans()},
    )

    assert process.returncode == 0, process.stderr
    manifest = json.loads((destination / "bundle.manifest.json").read_text(encoding="utf-8"))
    assert manifest["companion_hashes"] == {
        "bundle.plans.json": hashlib.sha256((destination / "bundle.plans.json").read_bytes()).hexdigest()
    }


def test_seed_staging_still_refuses_plans_leak_the_sanitizer_cannot_remove(tmp_path: Path) -> None:
    plans = _captured_plans()
    plans["/Users/maintainer/secret-key"] = 1
    process, destination = _stage_bundle(
        tmp_path, _clean_payload(), (".plans.json",), companion_payloads={".plans.json": plans}
    )

    assert process.returncode != 0
    assert "private path leak" in process.stderr
    assert "eligible=true" not in (tmp_path / "github-output").read_text(encoding="utf-8")
    assert "\tstaging_failed: " in (tmp_path / "seed-status.txt").read_text(encoding="utf-8")
    assert not destination.exists()


def test_seed_staging_refuses_plans_companion_that_is_not_an_object(tmp_path: Path) -> None:
    process, destination = _stage_bundle(
        tmp_path, _clean_payload(), (".plans.json",), companion_payloads={".plans.json": ["raw"]}
    )

    assert process.returncode != 0
    assert "\tstaging_failed: " in (tmp_path / "seed-status.txt").read_text(encoding="utf-8")
    assert not destination.exists()


def test_seed_workflow_reports_every_failed_cell() -> None:
    job = _workflow()["jobs"]["generate-seed-corpus"]
    steps = {step.get("name"): step for step in job["steps"]}
    record = steps["Record a failed cell"]
    upload = steps["Upload cell status"]

    assert record["if"] == "failure() && env.SELECTED == 'true'"
    assert "job_failed" in record["run"]
    assert '[ ! -f "$SEED_STATUS_FILE" ]' in record["run"]
    assert upload["if"] == "${{ !cancelled() && env.SELECTED == 'true' }}"
    assert "SEED_STATUS_FILE" in job["env"]
    assert "SEED_CELL" in job["env"]


def test_seed_staging_runs_in_the_project_environment_with_the_salt_secret() -> None:
    steps = _workflow()["jobs"]["generate-seed-corpus"]["steps"]
    stage = next(step for step in steps if step.get("name") == "Stage bundle in a fresh temp directory")

    assert "uv run -- python scripts/stage_seed_corpus_bundle.py" in stage["run"]
    assert stage["env"]["BENCHBOX_MACHINE_ID_SALT"] == "${{ secrets.BENCHBOX_MACHINE_ID_SALT }}"


@pytest.mark.parametrize(
    "payload, reason",
    [
        ({"summary": {"validation": "failed"}}, "validation_not_clean"),
        ({"summary": {"validation": "passed"}, "queries": []}, "no_queries"),
        ({"summary": {"validation": "passed"}, "queries": [{"id": "1", "ms": 1.0}]}, "insufficient_valid_queries"),
    ],
)
def test_seed_workflow_skips_unrankable_bundles(tmp_path: Path, payload: dict[str, Any], reason: str) -> None:
    process, destination = _stage_bundle(tmp_path, payload)

    assert process.returncode == 0, process.stderr
    assert "eligible=false" in (tmp_path / "github-output").read_text(encoding="utf-8")
    assert reason in (tmp_path / "seed-status.txt").read_text(encoding="utf-8")
    assert not destination.exists()


def test_seed_corpus_local_jobs_do_not_reference_cloud_credentials() -> None:
    workflow_text = WORKFLOW_PATH.read_text(encoding="utf-8").lower()
    assert "clickhouse-cloud" not in workflow_text
    assert "clickhouse_cloud" not in workflow_text
    assert "cloud_host" not in workflow_text
    assert "cloud_password" not in workflow_text
    assert "matrix.optional" not in workflow_text


def test_tpc_matrix_jobs_never_run_official_below_an_official_scale_point() -> None:
    from benchbox.core.tpcds.compliance import OFFICIAL_SCALE_POINTS as TPCDS_OFFICIAL_SCALE_POINTS
    from benchbox.core.tpch.compliance import OFFICIAL_SCALE_POINTS as TPCH_OFFICIAL_SCALE_POINTS

    official_points = {"tpch": TPCH_OFFICIAL_SCALE_POINTS, "tpcds": TPCDS_OFFICIAL_SCALE_POINTS}
    workflow = _workflow()
    entries = workflow["jobs"]["generate-seed-corpus"]["strategy"]["matrix"]["include"]
    for entry in entries:
        at_official_point = float(entry["scale_factor"]) in official_points.get(entry["benchmark"], frozenset())
        if entry.get("official", False):
            assert at_official_point, entry

    run_step = next(
        step["run"] for step in workflow["jobs"]["generate-seed-corpus"]["steps"] if step.get("name") == "Run benchmark"
    )
    assert 'if [ "${{ matrix.official }}" = "true" ]; then' in run_step
    assert "command+=(--official)" in run_step
    assert '"${command[@]}"' in run_step


def test_official_cells_run_the_full_specification() -> None:
    workflow = _workflow()
    entries = workflow["jobs"]["generate-seed-corpus"]["strategy"]["matrix"]["include"]
    run_step = next(
        step for step in workflow["jobs"]["generate-seed-corpus"]["steps"] if step.get("name") == "Run benchmark"
    )
    assert run_step["env"]["SEED_PHASES"] == "${{ matrix.phases || 'generate,load,power' }}"
    assert '--phases "$SEED_PHASES"' in run_step["run"]
    assert 'command+=(--streams "${{ matrix.streams }}")' in run_step["run"]
    assert "command+=(--benchmark-option tpch_refresh_functions=true)" in run_step["run"]
    required = {"tpch": {"power", "throughput"}, "tpcds": {"load", "power", "throughput", "maintenance"}}
    minimum_streams = {"tpch": 2, "tpcds": 4}
    official = [entry for entry in entries if entry.get("official", False)]
    assert official
    for entry in official:
        phases = set(entry.get("phases", "generate,load,power").split(","))
        assert required[entry["benchmark"]] <= phases, entry
        assert entry["streams"] >= minimum_streams[entry["benchmark"]], entry
    assert not [entry for entry in entries if not entry.get("official", False) and "phases" in entry]


def test_cedardb_cells_start_the_pinned_service_before_the_run() -> None:
    steps = _workflow()["jobs"]["generate-seed-corpus"]["steps"]
    names = [step.get("name") for step in steps]
    start = steps[names.index("Start CedarDB")]
    assert names.index("Authenticate to GHCR") < names.index("Start CedarDB") < names.index("Run benchmark")
    assert start["if"] == "env.SELECTED == 'true' && matrix.platform == 'cedardb'"
    assert start["env"]["CEDARDB_IMAGE"].startswith("ghcr.io/benchbox-dev/cedardb@sha256:")
    assert "docker/cedardb/docker-compose.yml up -d --wait" in start["run"]


def test_cedardb_cells_connect_with_the_compose_service_credentials() -> None:
    compose = yaml.safe_load((REPO_ROOT / "docker" / "cedardb" / "docker-compose.yml").read_text(encoding="utf-8"))
    service = compose["services"]["cedardb"]
    environment = service["environment"]
    host_port = service["ports"][0].split(":")[0]
    steps = _workflow()["jobs"]["generate-seed-corpus"]["steps"]
    run = next(step for step in steps if step.get("name") == "Run benchmark")["run"]

    assert f"--platform-option port={host_port}" in run
    assert f"--platform-option username={environment['CEDAR_USER']}" in run
    assert f"--platform-option 'password={environment['CEDAR_PASSWORD']}'" in run
    assert f"--platform-option admin_database={environment['CEDAR_DB']}" in run


def test_trino_cells_start_the_pinned_mirror_with_the_run_directory_mounted() -> None:
    compose = yaml.safe_load((REPO_ROOT / "docker" / "trino" / "docker-compose.yml").read_text(encoding="utf-8"))
    default_image = compose["services"]["trino"]["image"].removeprefix("${TRINO_IMAGE:-").removesuffix("}")
    tag_and_digest = default_image.partition(":")[2]
    job = _workflow()["jobs"]["generate-seed-corpus"]
    names = [step.get("name") for step in job["steps"]]
    authenticate = job["steps"][names.index("Authenticate to GHCR")]
    start = job["steps"][names.index("Start Trino")]

    assert names.index("Authenticate to GHCR") < names.index("Start Trino") < names.index("Run benchmark")
    assert "matrix.platform == 'trino'" in authenticate["if"]
    assert start["if"] == "env.SELECTED == 'true' && matrix.platform == 'trino'"
    assert "@sha256:" in tag_and_digest
    assert start["env"]["TRINO_IMAGE"] == f"ghcr.io/benchbox-dev/trino:{tag_and_digest}"
    assert start["env"]["BENCHBOX_DATA_DIR"] == "${{ env.BENCHBOX_OUTPUT_DIR }}"
    assert job["env"]["BENCHBOX_OUTPUT_DIR"].startswith("${{ github.workspace }}/")
    create_directory, start_service = start["run"].splitlines()
    assert create_directory == 'mkdir -p "$BENCHBOX_DATA_DIR"'
    assert start_service == "docker compose -f docker/trino/docker-compose.yml up -d --wait"


def test_trino_cells_pass_the_uat_connection_options() -> None:
    from tests.uat.docker_assets import platform_extra_opts

    steps = _workflow()["jobs"]["generate-seed-corpus"]["steps"]
    run = next(step for step in steps if step.get("name") == "Run benchmark")["run"]
    block = run.split('if [ "${{ matrix.platform }}" = "trino" ]; then', 1)[1].split("\nfi", 1)[0]
    options = re.findall(r"--platform-option (\S+)\)", block)

    assert options == platform_extra_opts("trino", env={})[1::2]


def test_trino_cells_run_only_benchmarks_uat_keeps_for_trino() -> None:
    from tests.uat import compatibility, matrix

    benchmarks = matrix.load_benchmarks()
    entries = _workflow()["jobs"]["generate-seed-corpus"]["strategy"]["matrix"]["include"]
    cells = [entry for entry in entries if entry["platform"] == "trino"]
    assert cells
    for entry in cells:
        rule = compatibility.compatibility_rule_for(
            "trino",
            entry["benchmark"],
            benchmarks[entry["benchmark"]],
            include_release_gate_runtime_envelopes=True,
            scale=float(entry["scale_factor"]),
        )
        assert rule is None, entry
        assert entry["official"] is False


def test_seed_corpus_pr_targets_develop() -> None:
    run = _create_pr_steps()["Open pull request"]

    assert "--base develop" in run
    assert "--base main" not in run
    assert "--base release" not in run


def test_seed_corpus_pr_opens_as_a_draft_on_the_seed_branch_prefix() -> None:
    steps = _create_pr_steps()

    assert "--draft" in steps["Open pull request"]
    assert _rendered_head_branch(steps["Create PR branch and commit"]).startswith("chore/seed-corpus-")


def test_seed_corpus_pr_regenerates_and_stages_inventory() -> None:
    steps = _workflow()["jobs"]["create-pr"]["steps"]
    names = [step.get("name") for step in steps]
    regenerate_index = names.index("Regenerate corpus inventory")
    stage_index = names.index("Check for new corpus changes")

    assert regenerate_index < stage_index
    assert "scripts/generate_corpus_inventory.py --write" in steps[regenerate_index]["run"]
    stage_script = steps[stage_index]["run"]
    assert "results-data/bundles/" in stage_script
    assert "results-data/corpus-inventory.json" in stage_script


GIT_IDENTITY = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@t",
}


def _run_check_step(tmp_path: Path, *, stage_bundle: bool, statuses: bool = True) -> tuple[dict[str, str], str]:
    git = ["git", "-C", str(tmp_path)]
    subprocess.run([*git, "init", "-q"], check=True)
    for name in (
        "results-data/bundles/.gitkeep",
        "results-data/corpus-inventory.json",
        "results-data/compliance-classes.json",
        "publication/ledger-seed.json",
    ):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}", encoding="utf-8")
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-qm", "base"], check=True, env={**os.environ, **GIT_IDENTITY})
    for name in (
        "results-data/corpus-inventory.json",
        "results-data/compliance-classes.json",
        "publication/ledger-seed.json",
    ):
        (tmp_path / name).write_text('{"regenerated": true}', encoding="utf-8")
    if stage_bundle:
        bundle = tmp_path / "results-data/bundles/tpch/duckdb/sf1/tpch_sf1_duckdb_sql_20261210_000000_abcdef01.json"
        bundle.parent.mkdir(parents=True)
        bundle.write_text("{}", encoding="utf-8")
    status = tmp_path / "seed-status"
    if statuses:
        status.mkdir()
        (status / "a.txt").write_text(
            "tpch--duckdb--sf1\teligible\ntpcds--duckdb--sf1\tineligible: failed\n", encoding="utf-8"
        )
    output, summary = tmp_path / "output", tmp_path / "summary"
    output.touch()
    summary.touch()
    script = _create_pr_steps()["Check for new corpus changes"]
    env = {**os.environ, "GITHUB_OUTPUT": str(output), "GITHUB_STEP_SUMMARY": str(summary)}
    subprocess.run(["bash", "-euo", "pipefail", "-c", script], cwd=tmp_path, env=env, check=True)
    result = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
    return result, summary.read_text(encoding="utf-8")


def test_seed_corpus_opens_no_pr_when_no_bundle_was_staged(tmp_path: Path) -> None:
    outputs, summary = _run_check_step(tmp_path, stage_bundle=False)

    assert outputs["no_changes"] == "true"
    assert "tpcds--duckdb--sf1" in summary
    assert "tpch--duckdb--sf1" not in summary
    staged = subprocess.run(
        ["git", "-C", str(tmp_path), "diff", "--cached", "--name-only"],
        capture_output=True,
        encoding="utf-8",
        check=True,
    ).stdout
    assert staged == ""


def test_seed_corpus_opens_no_pr_when_no_cell_status_was_downloaded(tmp_path: Path) -> None:
    outputs, summary = _run_check_step(tmp_path, stage_bundle=False, statuses=False)

    assert outputs["no_changes"] == "true"
    assert "No bundle was staged" in summary


def test_seed_corpus_opens_a_pr_when_a_bundle_was_staged(tmp_path: Path) -> None:
    outputs, _ = _run_check_step(tmp_path, stage_bundle=True)

    assert outputs["no_changes"] == "false"
    staged = subprocess.run(
        ["git", "-C", str(tmp_path), "diff", "--cached", "--name-only"],
        capture_output=True,
        encoding="utf-8",
        check=True,
    ).stdout.split()
    assert "publication/ledger-seed.json" in staged
    assert "results-data/corpus-inventory.json" in staged
    assert any(path.startswith("results-data/bundles/tpch/") for path in staged)


def test_seed_corpus_head_branch_can_never_target_the_release_branch() -> None:
    steps = _create_pr_steps()
    head = _rendered_head_branch(steps["Create PR branch and commit"])

    assert head.startswith("chore/seed-corpus-")
    assert not RELEASE_HEAD_RE.match(head)


def test_seed_corpus_pr_body_does_not_escape_backticks() -> None:
    run = _create_pr_steps()["Open pull request"]
    body = run.split("<<'EOF'", 1)[1].split("\nEOF", 1)[0]

    assert "`" in body, "sanity: the body is expected to contain backticks"
    assert "\\`" not in body
    assert "--body-file" in run
    assert "seed-status" in run


def test_release_head_regex_matches_real_release_branches() -> None:
    assert RELEASE_HEAD_RE.match("v0.3.1")
    assert RELEASE_HEAD_RE.match("v1.2.3-rc.1")
    assert not RELEASE_HEAD_RE.match("chore/seed-corpus-20260710-123")


def _create_pr_step_names() -> list[str]:
    steps = _workflow()["jobs"]["create-pr"]["steps"]
    return [step["name"] for step in steps if "name" in step]


def test_ledger_seed_is_recut_and_gated_after_corpus_validation() -> None:
    names = _create_pr_step_names()
    steps = _create_pr_steps()

    validate = names.index("Validate corpus before opening a PR")
    recut = names.index("Re-cut the publication ledger seed")
    gates = names.index("Run the publication gate suites")
    check = names.index("Check for new corpus changes")
    assert validate < recut < gates < check
    assert "git fetch --no-tags origin develop:refs/remotes/origin/develop" in steps[names[recut]]
    assert "scripts/publication/create_ledger_seed.py --accepted-ref origin/develop" in steps[names[recut]]
    assert steps[names[gates]].strip() == "make ledger-seed-gates"


def test_ledger_seed_gate_target_runs_the_publication_suites() -> None:
    makefile = make_targets.makefile_sources(REPO_ROOT)

    for suite in (
        "tests/unit/scripts/publication/test_ledger_seed.py",
        "tests/unit/scripts/publication/test_check_corpus_bijection.py",
        "tests/unit/scripts/test_site_inputs.py",
    ):
        assert suite in makefile
        assert (REPO_ROOT / suite).is_file()
    assert re.search(r"^ledger-seed-recut:\n(?:\t.*\n)*\t\$\(MAKE\) ledger-seed-gates$", makefile, re.MULTILINE)


def test_seed_pr_body_describes_the_ledger_seed_against_develop() -> None:
    body = " ".join(_create_pr_steps()["Open pull request"].split())

    assert "re-cut against the current `develop` tip" in body
    assert "published-results" not in body


def _local_run_payload() -> dict[str, Any]:
    payload = _clean_payload()
    payload["platform"] = {
        "name": "SQLite",
        "config": {"database_path": "/Users/maintainer/benchmark_runs/databases/hits.sqlite"},
        "raw_config": {"database_path": "/Users/maintainer/benchmark_runs/databases/hits.sqlite"},
        "tuning": {
            "applied": {
                "dropped": [],
                "statements": [
                    {"phase": "session", "statement": "PRAGMA query_only = false", "status": "harness_default"},
                    {"phase": "session", "statement": "PRAGMA read_uncommitted = true", "status": "harness_default"},
                ],
                "status": "not_applicable",
            },
            "validation_status": "not_applicable",
        },
    }
    return payload


def test_internal_staging_redacts_paths_and_tuning_diagnostics(tmp_path: Path) -> None:
    process, destination = _stage_bundle(tmp_path, _local_run_payload())

    assert process.returncode == 0, process.stderr
    staged_text = (destination / "bundle.json").read_text(encoding="utf-8")
    assert "/Users/maintainer" not in staged_text
    assert "PRAGMA" not in staged_text


def test_internal_staging_writes_internal_manifest_matching_staged_bytes(tmp_path: Path) -> None:
    process, destination = _stage_bundle(
        tmp_path, _local_run_payload(), (".plans.json",), companion_payloads={".plans.json": {}}
    )

    assert process.returncode == 0, process.stderr
    manifest = json.loads((destination / "bundle.manifest.json").read_text(encoding="utf-8"))
    assert manifest["result_source"] == "internal"
    assert manifest["funding"] == "unspecified"
    assert manifest["bundle_file"] == "bundle.json"
    assert manifest["bundle_hash"] == hashlib.sha256((destination / "bundle.json").read_bytes()).hexdigest()
    assert manifest["companion_hashes"] == {
        "bundle.plans.json": hashlib.sha256((destination / "bundle.plans.json").read_bytes()).hexdigest()
    }


def test_seed_staging_preserves_known_defect_evidence(tmp_path: Path) -> None:
    defects = ["defective-variant-or-loader-wrong-result"]
    process, destination = _stage_bundle(
        tmp_path,
        _clean_payload(),
        (".manifest.json",),
        companion_payloads={".manifest.json": {"known_defects": defects}},
    )

    assert process.returncode == 0, process.stderr
    path = destination / "bundle.json"
    manifest = json.loads(path.with_suffix(".manifest.json").read_text(encoding="utf-8"))
    assert manifest["known_defects"] == defects
    assert manifest["bundle_hash"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert _manifest_declares_internal_source(path) is True
    assert (manifest["result_source"], manifest["submitted_by"]) == ("internal", "maintainer")


@pytest.mark.parametrize(("flag", "expected"), [(None, "manual"), ("manual", "manual"), ("ci", "ci")])
def test_staging_stamps_the_requested_producer_and_defaults_to_manual(
    tmp_path: Path, flag: str | None, expected: str
) -> None:
    process, destination = _stage_bundle(tmp_path, _local_run_payload(), producer=flag)

    assert process.returncode == 0, process.stderr
    manifest = json.loads((destination / "bundle.manifest.json").read_text(encoding="utf-8"))
    assert manifest["producer"] == expected
    assert manifest["result_source"] == "internal"


def test_staging_refuses_an_unknown_producer(tmp_path: Path) -> None:
    process, _ = _stage_bundle(tmp_path, _local_run_payload(), producer="maintainer")

    assert process.returncode != 0


def _status_scope_filter() -> str:
    text = (REPO_ROOT / ".github" / "workflows" / "verify-seed-intake.yml").read_text(encoding="utf-8")
    start = text.index('[.[] | select(.name | startswith("seed-status--")) | .name] as $have')
    end = text.index("')", start)
    return text[start:end]


def _scoped(tmp_path: Path, statuses: list[str], artifacts: list[str]) -> bool:
    import json
    import shutil
    import subprocess

    if shutil.which("jq") is None:
        pytest.skip("the status scope filter runs under jq")
    document = json.dumps([{"name": name} for name in artifacts])
    program_file = tmp_path / "scope.jq"
    program_file.write_text(json.dumps(statuses) + " as $statuses | " + _status_scope_filter(), encoding="utf-8")
    result = subprocess.run(
        ["bash", "-c", 'jq -e -f "$1"', "bash", str(program_file)],
        input=document,
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode == 0


ALL_CELLS = ["seed-status--tpch--duckdb--sf1", "seed-status--tpcdi--duckdb--sf5", "seed-status--ssb--duckdb--sf1"]


def test_a_benchmark_filtered_dispatch_is_verified_against_only_the_cells_it_selected(tmp_path: Path) -> None:
    assert _scoped(tmp_path, ALL_CELLS, ["seed-status--tpcdi--duckdb--sf5", "seed-bundle--tpcdi--duckdb--sf5"])


def test_a_selected_benchmark_missing_one_of_its_cells_is_not_verified(tmp_path: Path) -> None:
    cells = [*ALL_CELLS, "seed-status--tpcdi--duckdb--sf10"]

    assert not _scoped(tmp_path, cells, ["seed-status--tpcdi--duckdb--sf5"])


def test_a_run_with_no_status_artifact_is_not_verified(tmp_path: Path) -> None:
    assert not _scoped(tmp_path, ALL_CELLS, [])


def test_only_cells_without_plannable_queries_skip_plan_capture() -> None:
    workflow = _workflow()
    entries = _workflow()["jobs"]["generate-seed-corpus"]["strategy"]["matrix"]["include"]
    run_step = next(
        step["run"] for step in workflow["jobs"]["generate-seed-corpus"]["steps"] if step.get("name") == "Run benchmark"
    )
    assert 'if [ "${{ matrix.capture_plans }}" != "false" ]; then' in run_step
    assert not [entry for entry in entries if entry.get("capture_plans") is False]
    assert all(cell["capture_plans"] is False for cell in seed_matrix(admitted_ci_cells()))
