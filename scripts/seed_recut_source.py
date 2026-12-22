#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import zipfile
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

SEED_WORKFLOW_PATH = ".github/workflows/seed-corpus.yml"
CREATE_PR_JOB = "Open PR with seed corpus bundles"
BENCHMARK_STEP = "Run benchmark"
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
    return sorted(seed, key=lambda artifact: artifact["name"])


def extract_flat(archive: Path, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive) as zf:
        if len(zf.namelist()) != len(set(zf.namelist())):
            raise RecutRefusal(f"{archive.name}: duplicate archive member")
        for info in zf.infolist():
            mode = (info.external_attr >> 16) & 0o170000
            if mode not in (0, 0o100000) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", info.orig_filename):
                raise RecutRefusal(f"{archive.name}: archive member {info.filename!r} is not a flat file")
        for info in zf.infolist():
            (dest / info.filename).write_bytes(zf.read(info))


def fetch_cell(
    artifacts: Sequence[dict[str, Any]],
    cell: str,
    dest: Path,
    download: Callable[[int, Path], None],
) -> dict[str, bool]:
    if not CELL.fullmatch(cell):
        raise RecutRefusal(f"{cell!r} is not a seed cell")
    by_name = {artifact["name"]: artifact for artifact in artifacts}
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
        extract_flat(archive, dest / kind)
        archive.unlink()
    return found


def gh_json(path: str) -> Any:
    out = subprocess.run(
        ["gh", "api", "--paginate", "--slurp", path], check=True, capture_output=True, encoding="utf-8"
    ).stdout
    return json.loads(out)


def check_inventory(jobs: Sequence[dict[str, Any]], artifacts: Sequence[dict[str, Any]]) -> None:
    expected = set()
    for job in jobs:
        suffix = job["name"].replace(" / ", "--")
        steps = {step["name"]: step["conclusion"] for step in job.get("steps") or []}
        if steps.get(BENCHMARK_STEP) in ("success", "failure") or steps.get("Upload cell status") == "success":
            expected.add(f"seed-status--{suffix}")
        if steps.get("Upload bundle artifact") == "success":
            if steps.get(BENCHMARK_STEP) != "success":
                raise RecutRefusal(f"{suffix}: bundle without a successful benchmark")
            expected.add(f"seed-bundle--{suffix}")
    if expected != {artifact["name"] for artifact in artifacts}:
        raise RecutRefusal("source artifact inventory differs from the measurement jobs")


def measurement_commit(repository: str, run_id: str, current_run_id: str) -> str:
    run = json.loads(
        subprocess.run(
            ["gh", "api", f"repos/{repository}/actions/runs/{run_id}"],
            check=True,
            capture_output=True,
            encoding="utf-8",
        ).stdout
    )
    check_run(run, repository, current_run_id)
    return run["head_sha"]


def load_measurement_source(repository: str, run_id: str, current_run_id: str) -> tuple[str, list[dict[str, Any]]]:
    source = measurement_commit(repository, run_id, current_run_id)
    attempt = 1
    jobs = [
        job
        for page in gh_json(f"repos/{repository}/actions/runs/{run_id}/attempts/{attempt}/jobs")
        for job in page["jobs"]
    ]
    check_jobs(jobs)
    artifacts = [
        a for page in gh_json(f"repos/{repository}/actions/runs/{run_id}/artifacts") for a in page["artifacts"]
    ]
    selected = select_artifacts(artifacts)
    check_inventory(jobs, selected)
    return source, selected


def cell_receipt(
    wrapper: str,
    measurement: str,
    source: str,
    artifacts: Sequence[dict[str, Any]],
    cell: str,
) -> bytes:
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


def gh_download(repository: str) -> Callable[[int, Path], None]:
    def download(artifact_id: int, target: Path) -> None:
        with target.open("wb") as handle:
            subprocess.run(
                ["gh", "api", f"repos/{repository}/actions/artifacts/{artifact_id}/zip"], check=True, stdout=handle
            )

    return download


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Fetch one cell of an earlier seed run's retained artifacts.")
    parser.add_argument("--repository", required=True)
    parser.add_argument("--source-run", required=True)
    parser.add_argument("--current-run", required=True)
    parser.add_argument("--cell", required=True)
    parser.add_argument("--dest", type=Path, required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        check_dispatch(
            os.environ["GITHUB_EVENT_NAME"],
            os.environ["GITHUB_REF"],
            os.environ.get("INPUT_BENCHMARK", ""),
            os.environ.get("INPUT_PLAN_CAPTURE_MEASUREMENT", ""),
        )
        if os.environ["GITHUB_RUN_ATTEMPT"] != "1":
            raise RecutRefusal("dispatch a fresh re-cut rather than re-running the publishing attempt")
        source, artifacts = load_measurement_source(args.repository, parse_run_id(args.source_run), args.current_run)
        found = fetch_cell(artifacts, args.cell, args.dest, gh_download(args.repository))
        if source != measurement_commit(args.repository, args.source_run, args.current_run):
            raise RecutRefusal("measurement changed during download")
        if found["status"]:
            receipt = cell_receipt(args.current_run, args.source_run, source, artifacts, args.cell)
            (args.dest / "status" / f"{args.cell}.source.json").write_bytes(receipt)
    except RecutRefusal as refusal:
        print(f"::error::{refusal}")
        return 1
    github_output = os.environ.get("GITHUB_OUTPUT")
    if github_output:
        with open(github_output, "a", encoding="utf-8") as handle:
            for kind, present in found.items():
                handle.write(f"{kind}={str(present).lower()}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
