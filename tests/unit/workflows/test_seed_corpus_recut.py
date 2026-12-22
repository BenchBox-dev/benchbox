from __future__ import annotations

import hashlib
import importlib.util
import io
import shlex
import stat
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
UPLOAD_START = "2026-12-20T18:14:28Z"
UPLOAD_END = "2026-12-20T18:14:30Z"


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
    entry = {
        "name": name,
        "id": artifact_id,
        "expired": False,
        "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
        "created_at": "2026-12-20T18:14:29Z",
    }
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
    assert "github.event.inputs.recut_from_run == ''" in generate["if"]
    assert "github.event.inputs.recut_from_run == ''" in wf["jobs"]["measure-plan-capture"]["if"]
    steps = {step["name"]: step for step in generate["steps"]}
    for name in (
        "Run benchmark",
        "Install BenchBox",
        "Stage bundle in a fresh temp directory",
        "Upload bundle artifact",
    ):
        assert "env.SELECTED == 'true'" in steps[name]["if"], name


def test_recut_republishes_under_the_names_intake_resolves() -> None:
    jobs = workflow()["jobs"]
    planner = jobs["recut-source"]
    assert planner["if"] == "github.event.inputs.recut_from_run != ''"
    publisher = jobs["recut-seed-corpus"]
    assert publisher["needs"] == "recut-source"
    assert publisher["name"] == "${{ matrix.name }}"
    assert publisher["strategy"]["matrix"] == "${{ fromJSON(needs.recut-source.outputs.matrix) }}"
    steps = {step["name"]: step for step in publisher["steps"] if "name" in step}
    for kind in ("status", "bundle"):
        upload = steps[f"Re-publish the recut cell {kind}"]["with"]
        assert upload["name"] == f"seed-{kind}--${{{{ matrix.cell }}}}"
        assert upload["if-no-files-found"] == "error"
    command = steps["Fetch the recut source cell artifacts"]["run"].replace("\\\n", " ")
    argv = shlex.split(command.removeprefix("uv run --locked --no-dev -- python -m scripts.seed_recut_source").strip())
    args = [
        part.replace("$CELL", CELL)
        .replace("$ARTIFACTS", "[]")
        .replace("$SOURCE_RUN", "111")
        .replace("$SOURCE_ATTEMPT", "1")
        for part in argv
    ]
    assert recut.build_parser().parse_args(args).cell == CELL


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


def test_seed_publication_waits_for_generation_or_recut() -> None:
    jobs = workflow()["jobs"]
    assert jobs["create-pr"]["needs"] == ["generate-seed-corpus", "recut-source", "recut-seed-corpus"]
    assert jobs["create-pr"]["name"] == "Open PR with seed corpus bundles"


def source_job(name: str, *, bundle: bool = True) -> dict[str, Any]:
    return {
        "name": name,
        "steps": [
            {"name": "Run benchmark", "conclusion": "success"},
            {
                "name": "Upload cell status",
                "conclusion": "success",
                "started_at": UPLOAD_START,
                "completed_at": UPLOAD_END,
            },
            {
                "name": "Upload bundle artifact",
                "conclusion": "success" if bundle else "skipped",
                "started_at": UPLOAD_START,
                "completed_at": UPLOAD_END,
            },
        ],
    }


def test_matrix_uses_original_source_cells_including_status_only_cells() -> None:
    jobs = [
        source_job("tpcdi / duckdb / sf5"),
        source_job("tpcdi / polars-df / sf3", bundle=False),
        {
            "name": "plan capture measurement / ${{ matrix.benchmark }} / ${{ matrix.platform }} / sf${{ matrix.scale_factor }}",
            "conclusion": "skipped",
        },
    ]
    artifacts = [
        artifact("seed-status--tpcdi--duckdb--sf5", 1),
        artifact("seed-bundle--tpcdi--duckdb--sf5", 2),
        artifact("seed-status--tpcdi--polars-df--sf3", 3),
    ]
    cells = {"tpcdi--duckdb--sf5": "disabled", "tpcdi--polars-df--sf3": "disabled"}
    matrix = recut.source_matrix(jobs, artifacts, cells, "workflow_dispatch")["include"]
    assert [(row["name"], row["cell"], [a["id"] for a in row["artifacts"]]) for row in matrix] == [
        ("tpcdi / duckdb / sf5", "tpcdi--duckdb--sf5", [1, 2]),
        ("tpcdi / polars-df / sf3", "tpcdi--polars-df--sf3", [3]),
    ]


@pytest.mark.parametrize(
    ("missing_job", "checkout"),
    [("tpcdi / polars-df / sf3", "skipped"), ("ssb / duckdb / sf1", "failure")],
)
def test_matrix_refuses_to_silently_omit_a_selected_job(missing_job: str, checkout: str) -> None:
    jobs = [
        source_job("tpcdi / duckdb / sf5"),
        {
            "name": missing_job,
            "steps": [
                {"name": "Checkout code", "conclusion": checkout},
                {"name": "Upload cell status", "conclusion": "skipped"},
                {"name": "Upload bundle artifact", "conclusion": "skipped"},
            ],
        },
    ]
    artifacts = [artifact("seed-status--tpcdi--duckdb--sf5", 1), artifact("seed-bundle--tpcdi--duckdb--sf5", 2)]
    missing_cell = missing_job.replace(" / ", "--")
    cells = {"tpcdi--duckdb--sf5": "disabled", missing_cell: "disabled"}
    with pytest.raises(recut.RecutRefusal, match=f"seed-status--{missing_cell}"):
        recut.source_matrix(jobs, artifacts, cells, "schedule")


def test_manual_filter_cannot_hide_an_absent_source_benchmark() -> None:
    job = source_job("tpcdi / duckdb / sf5")
    filtered = {
        "name": "ssb / duckdb / sf1",
        "conclusion": "success",
        "steps": [{"name": step, "conclusion": "skipped"} for step in recut.FILTERED_STEPS],
    }
    artifacts = [artifact("seed-status--tpcdi--duckdb--sf5", 1), artifact("seed-bundle--tpcdi--duckdb--sf5", 2)]
    cells = {"tpcdi--duckdb--sf5": "disabled", "ssb--duckdb--sf1": "default"}
    with pytest.raises(recut.RecutRefusal, match="missing declared jobs"):
        recut.source_matrix([job], artifacts, cells, "workflow_dispatch")
    with pytest.raises(recut.RecutRefusal, match="seed-status--ssb--duckdb--sf1"):
        recut.source_matrix([job, filtered], artifacts, cells, "schedule")
    matrix = recut.source_matrix([job, filtered], artifacts, cells, "workflow_dispatch")
    assert [row["cell"] for row in matrix["include"]] == ["tpcdi--duckdb--sf5"]


def test_source_artifact_must_come_from_the_attempts_upload_step() -> None:
    cell = "tpcdi--duckdb--sf5"
    jobs = [source_job("tpcdi / duckdb / sf5")]
    artifacts = [
        artifact(f"seed-status--{cell}", 1),
        artifact(f"seed-bundle--{cell}", 2, created_at="2026-12-20T18:13:00Z"),
    ]
    with pytest.raises(recut.RecutRefusal, match="not created during its source attempt"):
        recut.source_matrix(jobs, artifacts, {cell: "disabled"}, "workflow_dispatch")


def test_publication_refuses_to_drop_a_complete_benchmark() -> None:
    statuses_and_bundles = [
        artifact(f"seed-{kind}--{cell}", n)
        for n, (cell, kind) in enumerate(
            [
                ("tpcdi--duckdb--sf5", "status"),
                ("tpcdi--duckdb--sf5", "bundle"),
                ("ssb--duckdb--sf1", "status"),
                ("ssb--duckdb--sf1", "bundle"),
            ],
            1,
        )
    ]
    plan = recut.source_matrix(
        [source_job("tpcdi / duckdb / sf5"), source_job("ssb / duckdb / sf1")],
        statuses_and_bundles,
        {"tpcdi--duckdb--sf5": "disabled", "ssb--duckdb--sf1": "default"},
        "schedule",
    )
    recut.require_recut_uploads(plan, statuses_and_bundles)
    with pytest.raises(recut.RecutRefusal, match="complete planned status and bundle set"):
        recut.require_recut_uploads(plan, statuses_and_bundles[:2])


def test_run_attempt_must_not_change_while_selecting_artifacts(monkeypatch: pytest.MonkeyPatch) -> None:
    runs = iter([good_run(run_attempt=1), good_run(run_attempt=2)])
    monkeypatch.setattr(recut, "source_run", lambda *_: next(runs))
    monkeypatch.setattr(
        recut,
        "gh_json",
        lambda path: [{"jobs": MEASURED_JOBS}] if path.endswith("/jobs") else [{"artifacts": []}],
    )
    with pytest.raises(recut.RecutRefusal, match="changed attempts"):
        recut.load_source_matrix(REPOSITORY, "111", "222")


@pytest.mark.parametrize(
    ("policy", "updated"),
    [
        ({"official": True}, {"official": True, "plan_capture": "power"}),
        ({"capture_plans": False}, {"capture_plans": True}),
    ],
)
def test_plan_policy_changes_refuse_to_relabel_a_historical_bundle(
    policy: dict[str, Any], updated: dict[str, Any]
) -> None:
    def workflow_bytes(flags: dict[str, Any]) -> bytes:
        cell = {"benchmark": "tpcdi", "platform": "duckdb", "scale_factor": "5"} | flags
        return yaml.safe_dump(
            {"jobs": {"generate-seed-corpus": {"strategy": {"matrix": {"include": [cell]}}}}}
        ).encode()

    source = recut.workflow_cells(workflow_bytes(policy))
    matrix = recut.source_matrix(
        [source_job("tpcdi / duckdb / sf5")],
        [artifact("seed-status--tpcdi--duckdb--sf5", 1), artifact("seed-bundle--tpcdi--duckdb--sf5", 2)],
        source,
        "workflow_dispatch",
    )
    recut.check_plan_policy(matrix, source, source)
    for conflicting in (recut.workflow_cells(workflow_bytes(updated)), {}):
        with pytest.raises(recut.RecutRefusal, match="plan capture policy changed or the cell was removed"):
            recut.check_plan_policy(matrix, source, conflicting)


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
    assert guard["if"] == "github.event.inputs.recut_from_run != '' && needs.recut-seed-corpus.result != 'success'"
    assert "exit 1" in guard["run"]


@pytest.mark.parametrize(
    ("step", "reason"),
    [("Upload cell status", "did not retain"), ("Run benchmark", "without a successful benchmark")],
)
def test_failed_source_step_blocks_recut(step: str, reason: str) -> None:
    cell = "tpch--duckdb--sf1.0"
    job = source_job(cell.replace("--", " / "))
    next(item for item in job["steps"] if item["name"] == step)["conclusion"] = "failure"
    retained = [artifact(f"seed-{kind}--{cell}") for kind in ("status", "bundle")]
    with pytest.raises(recut.RecutRefusal, match=reason):
        recut.source_matrix([job], retained, {cell: "default"}, "schedule")


def test_duplicate_archive_member_cannot_overwrite_measurement(tmp_path: Path) -> None:
    path = tmp_path / "duplicate.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("result.json", b"first")
        with pytest.warns(UserWarning, match="Duplicate"):
            archive.writestr("result.json", b"second")
    with pytest.raises(recut.IntakeRefusal, match="duplicate or non-regular"):
        recut.read_flat_archive(path)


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


def test_fetch_refuses_a_cell_without_retained_status(tmp_path: Path) -> None:
    with pytest.raises(recut.RecutRefusal, match="no retained status"):
        recut.fetch_cell([], CELL, tmp_path, lambda *_: pytest.fail("nothing to download"))


def test_fetch_refuses_tampered_downloads(tmp_path: Path) -> None:
    genuine = zipped({"result.json": b"{}"})
    artifacts = [artifact(f"seed-status--{CELL}", data=genuine)]
    with pytest.raises(recut.RecutRefusal, match="digest"):
        recut.fetch_cell(
            artifacts, CELL, tmp_path, lambda _id, target: target.write_bytes(zipped({"result.json": b"evil"}))
        )


def test_fetch_refuses_nested_archive_members(tmp_path: Path) -> None:
    nested = zipped({"../escape.json": b"{}"})
    artifacts = [artifact(f"seed-status--{CELL}", data=nested)]
    with pytest.raises(recut.IntakeRefusal, match="flat archive entry"):
        recut.fetch_cell(artifacts, CELL, tmp_path, lambda _id, target: target.write_bytes(nested))
    assert not (tmp_path.parent / "escape.json").exists()


@pytest.mark.parametrize("shape", ["duplicate", "symlink", "empty"])
def test_fetch_rejects_malformed_archives_before_extracting(tmp_path: Path, shape: str) -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        if shape == "duplicate":
            zf.writestr("status.txt", b"first")
            with pytest.warns(UserWarning, match="Duplicate name"):
                zf.writestr("status.txt", b"second")
        elif shape == "symlink":
            info = zipfile.ZipInfo("status.txt")
            info.external_attr = stat.S_IFLNK << 16
            zf.writestr(info, b"target")
    data = buffer.getvalue()
    artifacts = [artifact(f"seed-status--{CELL}", data=data)]
    with pytest.raises(recut.IntakeRefusal, match="flat archive entry|empty artifact"):
        recut.fetch_cell(artifacts, CELL, tmp_path, lambda _id, target: target.write_bytes(data))
    assert not (tmp_path / "status").exists()
