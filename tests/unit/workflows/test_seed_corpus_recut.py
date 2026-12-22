from __future__ import annotations

import hashlib
import importlib.util
import io
import shlex
import sys
import zipfile
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = REPO_ROOT / ".github/workflows/seed-corpus.yml"
SPEC = importlib.util.spec_from_file_location("seed_recut_source", REPO_ROOT / "scripts/seed_recut_source.py")
assert SPEC and SPEC.loader
recut = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = recut
SPEC.loader.exec_module(recut)

pytestmark = [pytest.mark.unit, pytest.mark.fast]

REPOSITORY = "BenchBox-dev/BenchBox"
CELL = "tpch--duckdb--sf0.01"


MEASURED_JOBS = [
    {"name": "tpch / duckdb / sf0.01", "steps": [{"name": "Run benchmark", "conclusion": "success"}]},
    {"name": recut.CREATE_PR_JOB, "conclusion": "success"},
]


def good_run(**overrides: Any) -> dict[str, Any]:
    run = {
        "id": 111,
        "run_attempt": 1,
        "path": ".github/workflows/seed-corpus.yml",
        "event": "workflow_dispatch",
        "head_branch": "develop",
        "head_repository": {"full_name": "benchbox-dev/benchbox"},
        "status": "completed",
        "conclusion": "success",
    }
    return run | overrides


def artifact(name: str, artifact_id: int = 1, data: bytes = b"x", **overrides: Any) -> dict[str, Any]:
    entry = {"name": name, "id": artifact_id, "expired": False, "digest": "sha256:" + hashlib.sha256(data).hexdigest()}
    return entry | overrides


def zipped(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buffer.getvalue()


def workflow() -> dict[str, Any]:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def test_workflow_offers_recut_input_and_skips_generation_for_it() -> None:
    wf = workflow()
    on = wf.get("on", wf.get(True))
    assert on["workflow_dispatch"]["inputs"]["recut_from_run"]["default"] == ""
    generate = wf["jobs"]["generate-seed-corpus"]
    assert generate["env"]["SELECTED"].startswith("${{ github.event.inputs.recut_from_run == '' && ")
    assert generate["env"]["RECUT"] == "${{ github.event.inputs.recut_from_run != '' }}"
    steps = {step["name"]: step for step in generate["steps"]}
    for name in (
        "Run benchmark",
        "Install BenchBox",
        "Stage bundle in a fresh temp directory",
        "Upload bundle artifact",
    ):
        assert "env.SELECTED == 'true'" in steps[name]["if"], name
    assert steps["Fetch the recut source cell artifacts"]["if"] == "env.RECUT == 'true'"


def test_recut_republishes_under_the_names_intake_resolves() -> None:
    steps = {step["name"]: step for step in workflow()["jobs"]["generate-seed-corpus"]["steps"]}
    cell = "${{ matrix.benchmark }}--${{ matrix.platform }}--sf${{ matrix.scale_factor }}"
    assert steps["Re-publish the recut cell status"]["with"]["name"] == f"seed-status--{cell}"
    assert steps["Re-publish the recut cell bundle"]["with"]["name"] == f"seed-bundle--{cell}"
    command = steps["Fetch the recut source cell artifacts"]["run"].replace("\\\n", " ")
    argv = shlex.split(command.removeprefix("python3 scripts/seed_recut_source.py").strip())
    parsed = recut.build_parser().parse_args(
        [
            part.replace("${{ matrix.benchmark }}", "tpch")
            .replace("${{ matrix.platform }}", "duckdb")
            .replace("${{ matrix.scale_factor }}", "0.01")
            for part in argv
        ]
    )
    assert parsed.cell == "tpch--duckdb--sf0.01"
    assert recut.CELL.fullmatch(parsed.cell)


def test_recut_pr_names_its_source_run() -> None:
    steps = {step["name"]: step for step in workflow()["jobs"]["create-pr"]["steps"]}
    commit = steps["Create PR branch and commit"]
    assert commit["env"]["SOURCE_RUN"] == "${{ github.event.inputs.recut_from_run }}"
    assert "Seed-Run: ${{ github.run_id }}" in commit["run"]
    assert "Seed-Attempt: ${{ github.run_attempt }}" in commit["run"]
    assert "Seed-Source-Run: ${SOURCE_RUN}" in commit["run"]
    body = steps["Open pull request"]
    assert body["env"]["SOURCE_RUN"] == "${{ github.event.inputs.recut_from_run }}"
    assert "github.event.inputs" not in body["run"]


def test_normal_dispatch_keeps_the_job_graph_and_pr_job_name() -> None:
    jobs = workflow()["jobs"]
    assert "recut-source" not in jobs
    assert jobs["create-pr"]["needs"] == "generate-seed-corpus"
    assert jobs["create-pr"]["name"] == "Open PR with seed corpus bundles"


def test_accepts_a_successful_seed_run() -> None:
    recut.check_run(good_run(), REPOSITORY, "222")
    recut.check_jobs(MEASURED_JOBS)


@pytest.mark.parametrize(
    "override",
    [
        {"path": ".github/workflows/other.yml"},
        {"run_attempt": 2},
        {"run_attempt": None},
        {"conclusion": "failure"},
        {"conclusion": None, "status": "in_progress"},
        {"event": "pull_request"},
        {"head_branch": "feature"},
        {"head_repository": {"full_name": "attacker/BenchBox"}},
        {"id": 222},
    ],
)
def test_refuses_untrusted_or_unsuccessful_source_runs(override: dict[str, Any]) -> None:
    with pytest.raises(recut.RecutRefusal):
        recut.check_run(good_run(**override), REPOSITORY, "222")


def test_refuses_a_run_whose_pr_job_did_not_succeed() -> None:
    with pytest.raises(recut.RecutRefusal):
        recut.check_jobs([MEASURED_JOBS[0], {"name": recut.CREATE_PR_JOB, "conclusion": "failure"}])


def test_refuses_a_source_that_ran_no_benchmark() -> None:
    recut_run_jobs = [
        {"name": "tpch / duckdb / sf0.01", "steps": [{"name": "Run benchmark", "conclusion": "skipped"}]},
        MEASURED_JOBS[1],
    ]
    with pytest.raises(recut.RecutRefusal, match="measured nothing"):
        recut.check_jobs(recut_run_jobs)


def test_partial_recut_fails_before_any_pr_is_prepared() -> None:
    steps = workflow()["jobs"]["create-pr"]["steps"]
    names = [step["name"] for step in steps]
    guard = steps[names.index("Refuse a partial recut")]
    assert names.index("Refuse a partial recut") < names.index("Stage bundle artifacts in the nested corpus layout")
    assert guard["if"] == "github.event.inputs.recut_from_run != '' && needs.generate-seed-corpus.result != 'success'"
    assert "exit 1" in guard["run"]


def test_failed_setup_status_upload_cannot_disappear_from_source() -> None:
    job = {"name": "tpch / duckdb / sf1.0", "steps": [{"name": "Upload cell status", "conclusion": "failure"}]}
    with pytest.raises(recut.RecutRefusal, match="inventory"):
        recut.check_inventory([job], [])


def test_bundle_upload_without_measurement_is_not_a_source() -> None:
    job = {"name": "tpch / duckdb / sf1.0", "steps": [{"name": "Upload bundle artifact", "conclusion": "success"}]}
    with pytest.raises(recut.RecutRefusal, match="without a successful benchmark"):
        recut.check_inventory([job], [artifact("seed-bundle--tpch--duckdb--sf1.0")])


def test_deleted_benchmark_cannot_disappear_from_recut_inventory() -> None:
    jobs = [
        {
            "name": f"{benchmark} / duckdb / sf1.0",
            "steps": [
                {"name": step, "conclusion": "success"}
                for step in ("Run benchmark", "Upload cell status", "Upload bundle artifact")
            ],
        }
        for benchmark in ("tpch", "tpcds")
    ]
    retained = [artifact(f"seed-{kind}--tpch--duckdb--sf1.0") for kind in ("status", "bundle")]
    with pytest.raises(recut.RecutRefusal, match="inventory"):
        recut.check_inventory(jobs, retained)
    recut.check_inventory(
        jobs, retained + [artifact(f"seed-{kind}--tpcds--duckdb--sf1.0") for kind in ("status", "bundle")]
    )


def test_duplicate_archive_member_cannot_overwrite_measurement(tmp_path: Path) -> None:
    path = tmp_path / "duplicate.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("result.json", b"first")
        with pytest.warns(UserWarning, match="Duplicate"):
            archive.writestr("result.json", b"second")
    with pytest.raises(recut.RecutRefusal, match="duplicate archive member"):
        recut.extract_flat(path, tmp_path / "out")


def test_refuses_missing_and_expired_artifacts() -> None:
    with pytest.raises(recut.RecutRefusal, match="no retained"):
        recut.select_artifacts([artifact("seed-status--tpch--duckdb--sf1")])
    with pytest.raises(recut.RecutRefusal, match="no retained"):
        recut.select_artifacts([])
    with pytest.raises(recut.RecutRefusal, match="expired"):
        recut.select_artifacts([artifact(f"seed-status--{CELL}"), artifact(f"seed-bundle--{CELL}", 2, expired=True)])
    with pytest.raises(recut.RecutRefusal, match="status"):
        recut.select_artifacts([artifact(f"seed-bundle--{CELL}")])


def test_refuses_artifacts_without_a_digest() -> None:
    with pytest.raises(recut.RecutRefusal, match="digest"):
        recut.select_artifacts([artifact(f"seed-bundle--{CELL}", digest=None)])


@pytest.mark.parametrize(
    ("event", "ref", "benchmark_filter", "measurement"),
    [
        ("schedule", "refs/heads/develop", "", ""),
        ("workflow_dispatch", "refs/heads/feature", "", ""),
        ("workflow_dispatch", "refs/heads/develop", "tpch", ""),
        ("workflow_dispatch", "refs/heads/develop", "", "true"),
    ],
)
def test_refuses_recut_dispatches_outside_develop_or_with_filters(
    event: str, ref: str, benchmark_filter: str, measurement: str
) -> None:
    with pytest.raises(recut.RecutRefusal):
        recut.check_dispatch(event, ref, benchmark_filter, measurement)


@pytest.mark.parametrize("value", ["", "abc", "0", "12 3", "1;rm", "-5"])
def test_refuses_non_numeric_run_ids(value: str) -> None:
    with pytest.raises(recut.RecutRefusal):
        recut.parse_run_id(value)


def test_fetch_reproduces_bytes_and_verifies_digests(tmp_path: Path) -> None:
    bundle = zipped({"result.json": b'{"a": 1}', "manifest.json": b"{}"})
    status = zipped({f"{CELL}.txt": b"eligible"})
    archives = {1: status, 2: bundle}
    artifacts = [
        {
            "name": f"seed-status--{CELL}",
            "id": 1,
            "expired": False,
            "digest": "sha256:" + hashlib.sha256(status).hexdigest(),
        },
        {
            "name": f"seed-bundle--{CELL}",
            "id": 2,
            "expired": False,
            "digest": "sha256:" + hashlib.sha256(bundle).hexdigest(),
        },
    ]

    def download(artifact_id: int, target: Path) -> None:
        target.write_bytes(archives[artifact_id])

    found = recut.fetch_cell(artifacts, CELL, tmp_path, download)
    assert found == {"status": True, "bundle": True}
    assert (tmp_path / "bundle" / "result.json").read_bytes() == b'{"a": 1}'
    assert (tmp_path / "status" / f"{CELL}.txt").read_bytes() == b"eligible"


def test_fetch_skips_cells_the_source_did_not_run(tmp_path: Path) -> None:
    found = recut.fetch_cell([], CELL, tmp_path, lambda *_: pytest.fail("nothing to download"))
    assert found == {"status": False, "bundle": False}


def test_fetch_refuses_tampered_downloads(tmp_path: Path) -> None:
    genuine = zipped({"result.json": b"{}"})
    artifacts = [
        {
            "name": f"seed-bundle--{CELL}",
            "id": 2,
            "expired": False,
            "digest": "sha256:" + hashlib.sha256(genuine).hexdigest(),
        }
    ]
    with pytest.raises(recut.RecutRefusal, match="digest"):
        recut.fetch_cell(
            artifacts, CELL, tmp_path, lambda _id, target: target.write_bytes(zipped({"result.json": b"evil"}))
        )


def test_fetch_refuses_nested_archive_members(tmp_path: Path) -> None:
    nested = zipped({"../escape.json": b"{}"})
    artifacts = [
        {
            "name": f"seed-bundle--{CELL}",
            "id": 2,
            "expired": False,
            "digest": "sha256:" + hashlib.sha256(nested).hexdigest(),
        }
    ]
    with pytest.raises(recut.RecutRefusal, match="flat"):
        recut.fetch_cell(artifacts, CELL, tmp_path, lambda _id, target: target.write_bytes(nested))
    assert not (tmp_path.parent / "escape.json").exists()
