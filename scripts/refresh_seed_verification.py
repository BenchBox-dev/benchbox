from __future__ import annotations

import os
import subprocess
from typing import Any

from seed_addition_guard import gh_runs, verifier_outcome
from seed_review_handoff import CI_WORKFLOW, SEED_BRANCH, attested, current, flatten, gh_json


def refreshed_state(repo: str, pull: dict[str, Any]) -> str:
    head = pull["head"]["sha"]
    repo_id = pull["base"]["repo"]["id"]
    pages = gh_json(
        f"repos/{repo}/actions/workflows/ci.yml/runs?event=pull_request&head_sha={head}&per_page=100", paginate=True
    )
    runs = flatten(pages, "workflow_runs")
    if not runs or any(page["total_count"] != len(runs) for page in pages):
        return "pending"
    runs = [run for run in runs if run["name"] == "CI" and run.get("display_title") != "CI (text edit)"]
    if not runs:
        return "pending"
    run = max(runs, key=lambda row: (row["run_started_at"], row["id"], row["run_attempt"]))
    if run["path"] != CI_WORKFLOW or not current(run, repo_id, pull) or run["status"] != "completed":
        return "pending"
    jobs = flatten(
        gh_json(f"repos/{repo}/actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs", paginate=True), "jobs"
    )
    if not attested(run, repo_id, jobs) or run["pull_requests"][0]["number"] != pull["number"]:
        return "failure"
    checked = verifier_outcome(gh_runs(repo, head), repo, head, pull["base"]["sha"])
    return {None: "pending", False: "failure", True: "success"}[checked]


def publish(repo: str, head: str, state: str) -> None:
    subprocess.run(
        [
            "gh",
            "api",
            f"repos/{repo}/statuses/{head}",
            "-f",
            "context=results-data",
            "-f",
            f"state={state}",
            "-f",
            "description=Seed verification against the current develop policy",
        ],
        check=True,
        stdout=subprocess.DEVNULL,
    )


def main() -> None:
    repo = os.environ["GITHUB_REPOSITORY"]
    target = os.environ.get("HEAD_FILTER")
    for page in gh_json(f"repos/{repo}/pulls?state=open&base=develop&per_page=100", paginate=True):
        for pull in page:
            head = pull["head"]
            if target and head["sha"] != target:
                continue
            if (
                not SEED_BRANCH.fullmatch(head["ref"])
                or (head.get("repo") or {}).get("id") != pull["base"]["repo"]["id"]
            ):
                continue
            publish(repo, head["sha"], "pending")
            state = refreshed_state(repo, pull)
            fresh = gh_json(f"repos/{repo}/pulls/{pull['number']}")
            if (
                fresh["state"] == "open"
                and fresh["head"]["sha"] == head["sha"]
                and fresh["base"]["sha"] == pull["base"]["sha"]
                and state != "pending"
            ):
                publish(repo, head["sha"], state)


if __name__ == "__main__":
    main()
