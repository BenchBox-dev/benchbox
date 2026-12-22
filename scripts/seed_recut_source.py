#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any
from zipfile import BadZipFile

import yaml

from scripts.verify_seed_intake import Refusal as IntakeRefusal, read_flat_archive

SEED_WORKFLOW_PATH = ".github/workflows/seed-corpus.yml"
CREATE_PR_JOB = "Open PR with seed corpus bundles"
BENCHMARK_STEP = "Run benchmark"
UPLOAD_STEPS = {"Upload cell status": "status", "Upload bundle artifact": "bundle"}
FILTERED_STEPS = ("Checkout code", BENCHMARK_STEP, *UPLOAD_STEPS)
TRUSTED_BRANCH = "develop"
TRUSTED_EVENTS = ("schedule", "workflow_dispatch")
RUN_ID = re.compile(r"[1-9][0-9]{0,18}")
ARTIFACT_NAME = re.compile(r"seed-(bundle|status)--[A-Za-z0-9][A-Za-z0-9._-]*")
DIGEST = re.compile(r"sha256:[a-f0-9]{64}")
CELL = re.compile(r"[a-z0-9][a-z0-9_-]*--[a-z0-9][a-z0-9_-]*--sf[0-9][0-9.]*")


class RecutRefusal(Exception):
    pass


def parse_run_id(value: str) -> str:
    if not RUN_ID.fullmatch(value):
        raise RecutRefusal(f"recut source {value!r} is not a workflow run id")
    return value


def check_dispatch(event: str, ref: str, benchmark: str, plan_capture_measurement: str) -> None:
    if event != "workflow_dispatch" or ref != f"refs/heads/{TRUSTED_BRANCH}":
        raise RecutRefusal(f"a recut must be dispatched on {TRUSTED_BRANCH}, got {event} on {ref}")
    if benchmark:
        raise RecutRefusal("a recut reuses every cell of its source run; leave benchmark blank")
    if plan_capture_measurement == "true":
        raise RecutRefusal("a recut cannot be combined with plan capture measurement")


def check_run(run: dict[str, Any], repository: str, current_run_id: str) -> None:
    if str(run.get("id")) == current_run_id:
        raise RecutRefusal("a recut cannot name its own run")
    head_repository = (run.get("head_repository") or {}).get("full_name", "")
    checks = (
        (run.get("path") == SEED_WORKFLOW_PATH, f"source run is not a {SEED_WORKFLOW_PATH} run"),
        (run.get("event") in TRUSTED_EVENTS, f"source run event {run.get('event')!r} is not trusted"),
        (run.get("head_branch") == TRUSTED_BRANCH, f"source run is not on {TRUSTED_BRANCH}"),
        (head_repository.lower() == repository.lower(), "source run is from another repository"),
        (run.get("status") == "completed", "source run has not completed"),
        (run.get("run_attempt") == 1, "cannot attribute artifacts to one measurement attempt; remeasure"),
        (run.get("conclusion") == "success", f"source run concluded {run.get('conclusion')!r}, not success"),
    )
    for ok, message in checks:
        if not ok:
            raise RecutRefusal(message)


def check_jobs(jobs: Sequence[dict[str, Any]]) -> None:
    published = [job for job in jobs if job.get("name") == CREATE_PR_JOB and job.get("conclusion") == "success"]
    if len(published) != 1:
        raise RecutRefusal(f"source run has no successful {CREATE_PR_JOB!r} job")
    measured = [
        step
        for job in jobs
        for step in job.get("steps") or []
        if step.get("name") == BENCHMARK_STEP and step.get("conclusion") == "success"
    ]
    if not measured:
        raise RecutRefusal("source run measured nothing (a recut cannot be the source of another recut)")


def select_artifacts(artifacts: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    seed = [artifact for artifact in artifacts if str(artifact.get("name", "")).startswith("seed-")]
    for artifact in seed:
        if artifact.get("expired") is not False:
            raise RecutRefusal(f"{artifact.get('name')}: artifact has expired")
        if not ARTIFACT_NAME.fullmatch(artifact["name"]):
            raise RecutRefusal(f"{artifact['name']}: unexpected seed artifact name")
        if not DIGEST.fullmatch(str(artifact.get("digest"))):
            raise RecutRefusal(f"{artifact['name']}: artifact has no sha256 digest")
    names = [artifact["name"] for artifact in seed]
    if len(names) != len(set(names)):
        raise RecutRefusal("source run has duplicate seed artifacts")
    statuses = {name.removeprefix("seed-status--") for name in names if name.startswith("seed-status--")}
    bundles = {name.removeprefix("seed-bundle--") for name in names if name.startswith("seed-bundle--")}
    if not bundles:
        raise RecutRefusal("source run has no retained seed-bundle artifacts")
    if not bundles <= statuses:
        raise RecutRefusal(f"bundles without a status artifact: {sorted(bundles - statuses)}")
    return seed


def workflow_cells(workflow: bytes) -> dict[str, str]:
    entries = yaml.safe_load(workflow)["jobs"]["generate-seed-corpus"]["strategy"]["matrix"]["include"]
    cells = {}
    for cell in entries:
        name = f"{cell['benchmark']}--{cell['platform']}--sf{cell['scale_factor']}"
        if not CELL.fullmatch(name) or name in cells:
            raise RecutRefusal(f"invalid or duplicate workflow cell {name!r}")
        if cell.get("official") is True:
            mode = "power" if cell.get("plan_capture") == "power" else "disabled"
        else:
            mode = "disabled" if cell.get("capture_plans") is False else "default"
        cells[name] = mode
    return cells


def source_jobs_for_matrix(
    jobs: Sequence[dict[str, Any]], cells: dict[str, str], event: str
) -> dict[str, dict[str, Any]]:
    by_cell = {}
    for job in jobs:
        if " / " not in job["name"]:
            continue
        cell = job["name"].replace(" / ", "--")
        if not CELL.fullmatch(cell) and job.get("conclusion") == "skipped":
            continue
        if cell not in cells or cell in by_cell:
            raise RecutRefusal(f"unexpected or duplicate source job {job['name']!r}")
        by_cell[cell] = job
    if by_cell.keys() != cells.keys():
        raise RecutRefusal(f"source attempt is missing declared jobs: {sorted(cells.keys() - by_cell.keys())}")

    selected = {}
    for cell, job in by_cell.items():
        steps = {step["name"]: step["conclusion"] for step in job.get("steps") or []}
        filtered = job.get("conclusion") == "success" and all(steps.get(name) == "skipped" for name in FILTERED_STEPS)
        if event == "schedule" or not filtered:
            selected[cell] = job
    if selected.keys() != cells.keys():
        benchmarks = {cell.split("--")[0] for cell in selected}
        if len(benchmarks) != 1 or set(selected) != {cell for cell in cells if cell.split("--")[0] in benchmarks}:
            raise RecutRefusal("source dispatch did not run the full seed matrix or one complete benchmark")
    return selected


def require_upload_time(artifact: dict[str, Any], step: dict[str, Any]) -> None:
    try:
        started = datetime.fromisoformat(step["started_at"])
        uploaded = datetime.fromisoformat(artifact["created_at"])
        completed = datetime.fromisoformat(step["completed_at"])
        if started <= uploaded <= completed:
            return
    except (ValueError, TypeError, KeyError) as exc:
        raise RecutRefusal(f"{artifact['name']}: cannot establish upload time") from exc
    raise RecutRefusal(f"{artifact['name']}: artifact was not created during its source attempt upload step")


def source_matrix(
    jobs: Sequence[dict[str, Any]], artifacts: Sequence[dict[str, Any]], cells: dict[str, str], event: str
) -> dict[str, Any]:
    remaining = {artifact["name"]: artifact for artifact in select_artifacts(artifacts)}
    rows = []
    for cell, job in sorted(source_jobs_for_matrix(jobs, cells, event).items()):
        uploads = {
            UPLOAD_STEPS[step["name"]]: step
            for step in job.get("steps") or []
            if step["name"] in UPLOAD_STEPS and step["conclusion"] == "success"
        }
        if "bundle" in uploads and not any(
            step["name"] == BENCHMARK_STEP and step["conclusion"] == "success" for step in job["steps"]
        ):
            raise RecutRefusal(f"{cell}: bundle without a successful benchmark")
        if "status" not in uploads:
            raise RecutRefusal(f"source job {job['name']!r} did not retain seed-status--{cell}")
        files = []
        for kind, step in uploads.items():
            artifact_name = f"seed-{kind}--{cell}"
            artifact = remaining.pop(artifact_name, None)
            if artifact is None:
                raise RecutRefusal(f"source job {job['name']!r} uploaded {artifact_name}, but it is not available")
            require_upload_time(artifact, step)
            files.append({key: artifact[key] for key in ("name", "id", "digest")})
        rows.append({"name": job["name"], "cell": cell, "artifacts": files})
    if remaining:
        raise RecutRefusal(f"retained artifacts have no successful source upload: {sorted(remaining)}")
    return {"include": rows}


def check_plan_policy(matrix: dict[str, Any], source: dict[str, str], current: dict[str, str]) -> None:
    for row in matrix["include"]:
        cell = row["cell"]
        if source[cell] != current.get(cell) and any(
            artifact["name"].startswith("seed-bundle--") for artifact in row["artifacts"]
        ):
            raise RecutRefusal(f"{row['name']}: plan capture policy changed or the cell was removed; run a fresh seed")


def fetch_cell(
    artifacts: Sequence[dict[str, Any]],
    cell: str,
    dest: Path,
    download: Callable[[int, Path], None],
) -> dict[str, bool]:
    if not CELL.fullmatch(cell):
        raise RecutRefusal(f"{cell!r} is not a seed cell")
    by_name = {artifact["name"]: artifact for artifact in artifacts}
    if f"seed-status--{cell}" not in by_name:
        raise RecutRefusal(f"{cell!r} has no retained status")
    found: dict[str, bool] = {}
    for kind in ("status", "bundle"):
        artifact = by_name.get(f"seed-{kind}--{cell}")
        found[kind] = artifact is not None
        if artifact is None:
            continue
        archive = dest / f"{kind}.zip"
        dest.mkdir(parents=True, exist_ok=True)
        download(artifact["id"], archive)
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        if f"sha256:{digest}" != artifact["digest"]:
            raise RecutRefusal(f"{artifact['name']}: downloaded bytes do not match the artifact digest")
        files = read_flat_archive(archive)
        target = dest / kind
        target.mkdir()
        for name, data in files.items():
            (target / name).write_bytes(data)
        archive.unlink()
    return found


def gh_json(path: str) -> Any:
    out = subprocess.run(
        ["gh", "api", "--paginate", "--slurp", path], check=True, capture_output=True, encoding="utf-8"
    ).stdout
    return json.loads(out)


def source_run(repository: str, run_id: str) -> dict[str, Any]:
    return json.loads(subprocess.check_output(["gh", "api", f"repos/{repository}/actions/runs/{run_id}"]))


def require_source_attempt(repository: str, run_id: str, attempt: int) -> None:
    current = source_run(repository, run_id)
    if current["run_attempt"] != attempt or current["status"] != "completed" or current["conclusion"] != "success":
        raise RecutRefusal(f"source run {run_id} changed attempts or is no longer successful")


def run_artifacts(repository: str, run_id: str) -> list[dict[str, Any]]:
    return [a for page in gh_json(f"repos/{repository}/actions/runs/{run_id}/artifacts") for a in page["artifacts"]]


def measurement_commit(repository: str, run_id: str, current_run_id: str) -> str:
    run = source_run(repository, run_id)
    check_run(run, repository, current_run_id)
    return run["head_sha"]


def load_source_matrix(repository: str, run_id: str, current_run_id: str) -> tuple[str, dict[str, Any]]:
    run = source_run(repository, run_id)
    check_run(run, repository, current_run_id)
    attempt = run["run_attempt"]
    jobs = [
        job
        for page in gh_json(f"repos/{repository}/actions/runs/{run_id}/attempts/{attempt}/jobs")
        for job in page["jobs"]
    ]
    check_jobs(jobs)
    artifacts = run_artifacts(repository, run_id)
    require_source_attempt(repository, run_id, attempt)
    source_workflow = subprocess.check_output(
        [
            "gh",
            "api",
            "-H",
            "Accept: application/vnd.github.raw+json",
            f"repos/{repository}/contents/{SEED_WORKFLOW_PATH}?ref={run['head_sha']}",
        ]
    )
    cells = workflow_cells(source_workflow)
    matrix = source_matrix(jobs, artifacts, cells, run["event"])
    check_plan_policy(matrix, cells, workflow_cells(Path(SEED_WORKFLOW_PATH).read_bytes()))
    require_source_attempt(repository, run_id, attempt)
    return run["head_sha"], matrix


def load_measurement_source(repository: str, run_id: str, current_run_id: str) -> tuple[str, list[dict[str, Any]]]:
    source, matrix = load_source_matrix(repository, run_id, current_run_id)
    return source, [artifact for row in matrix["include"] for artifact in row["artifacts"]]


def cell_receipt(wrapper: str, measurement: str, source: str, artifacts: Sequence[dict[str, Any]], cell: str) -> bytes:
    selected = {
        a["name"]: [a["id"], a["digest"]]
        for a in artifacts
        if a["name"] in (f"seed-status--{cell}", f"seed-bundle--{cell}")
    }
    record = {
        "wrapper": wrapper,
        "wrapper_attempt": 1,
        "measurement": measurement,
        "measurement_attempt": 1,
        "sha": source,
        "artifacts": selected,
    }
    return json.dumps(record, sort_keys=True).encode()


def require_recut_uploads(matrix: dict[str, Any], artifacts: Sequence[dict[str, Any]]) -> None:
    expected = sorted(artifact["name"] for row in matrix["include"] for artifact in row["artifacts"])
    actual = sorted(artifact["name"] for artifact in select_artifacts(artifacts))
    if actual != expected:
        raise RecutRefusal("re-cut uploads do not match the complete planned status and bundle set")


def gh_download(repository: str) -> Callable[[int, Path], None]:
    def download(artifact_id: int, target: Path) -> None:
        with target.open("wb") as handle:
            subprocess.run(
                ["gh", "api", f"repos/{repository}/actions/artifacts/{artifact_id}/zip"], check=True, stdout=handle
            )

    return download


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Re-publish an earlier seed run's retained artifacts.")
    parser.add_argument("--repository", required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("plan")
    plan.add_argument("--source-run", required=True)
    plan.add_argument("--current-run", required=True)
    copy = commands.add_parser("copy")
    verify = commands.add_parser("verify")
    for command in (copy, verify):
        command.add_argument("--source-run", type=parse_run_id, required=True)
        command.add_argument("--source-attempt", type=int, required=True)
    verify.add_argument("--current-run", required=True)
    verify.add_argument("--matrix", required=True, type=json.loads)
    copy.add_argument("--cell", required=True)
    copy.add_argument("--artifacts", required=True, type=json.loads)
    copy.add_argument("--dest", type=Path, required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if os.environ["GITHUB_RUN_ATTEMPT"] != "1":
            raise RecutRefusal("dispatch a fresh re-cut rather than re-running the publishing attempt")
        if args.command == "plan":
            check_dispatch(
                os.environ["GITHUB_EVENT_NAME"],
                os.environ["GITHUB_REF"],
                os.environ.get("INPUT_BENCHMARK", ""),
                os.environ.get("INPUT_PLAN_CAPTURE_MEASUREMENT", ""),
            )
            _, matrix = load_source_matrix(args.repository, parse_run_id(args.source_run), args.current_run)
            outputs = {"attempt": "1", "matrix": json.dumps(matrix, separators=(",", ":"))}
        elif args.command == "copy":
            wrapper = os.environ["GITHUB_RUN_ID"]
            source = measurement_commit(args.repository, args.source_run, wrapper)
            found = fetch_cell(args.artifacts, args.cell, args.dest, gh_download(args.repository))
            require_source_attempt(args.repository, args.source_run, args.source_attempt)
            receipt = cell_receipt(wrapper, args.source_run, source, args.artifacts, args.cell)
            (args.dest / "status" / f"{args.cell}.source.json").write_bytes(receipt)
            outputs = {"bundle": str(found["bundle"]).lower()}
        else:
            require_recut_uploads(args.matrix, run_artifacts(args.repository, args.current_run))
            require_source_attempt(args.repository, args.source_run, args.source_attempt)
            outputs = {}
    except (RecutRefusal, IntakeRefusal, BadZipFile) as refusal:
        print(f"::error::{refusal}")
        return 1
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as handle:
        for name, value in outputs.items():
            handle.write(f"{name}={value}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
